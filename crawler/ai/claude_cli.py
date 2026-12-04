"""
Low-level runner for Claude Code CLI headless mode.

Authenticates with the user's Claude Max subscription via the
CLAUDE_CODE_OAUTH_TOKEN environment variable (created once with
`claude setup-token`, valid ~1 year). No per-token API billing —
each invocation consumes subscription quota instead, so callers
batch work into as few invocations as possible.

IMPORTANT: never pass `--bare` — bare mode skips OAuth token reads
and would silently drop subscription auth.
"""

import asyncio
import json
import logging
import os
import shutil
from typing import Any, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

# Substrings the CLI emits when a subscription usage window is exhausted.
# Exhaustion is a hard stop until the 5-hour/weekly window resets — not a
# retryable 429 — so callers must stop cleanly instead of retrying.
# They are only matched against FAILED calls (nonzero exit or an is_error
# envelope): a successful call's structured_output/result is model-written
# text about the articles and can legitimately contain e.g. "limit reached".
# Lowercase substrings; "ve hit your"/"ve reached your" match both straight
# and curly apostrophes. Mirrors the CLI's own quota-message prefixes
# ("You've hit your 5-hour/weekly/Sonnet/Opus limit · resets ...",
# "You've reached your ...", "You're out of usage credits"). A bare
# "limit reached" is deliberately absent: the CLI also fails with
# "Context limit reached" etc., which are not quota stops.
_QUOTA_MARKERS = (
    "ve hit your",
    "ve reached your",
    "out of usage credits",
    "session limit",
    "weekly limit",
    "5-hour limit",
    "sonnet limit",
    "opus limit",
    "usage limit reached",
    "usage credit limit",
)


class ClaudeQuotaExhausted(Exception):
    """Raised when the Claude subscription usage window is exhausted."""


class ClaudeCLIError(Exception):
    """Raised when the Claude CLI fails for a non-quota reason."""


def preflight() -> Tuple[bool, str]:
    """Check the CLI is installed and credentials are present.

    Costs no quota. Returns (ok, message).
    """
    if shutil.which("claude") is None:
        return False, (
            "Claude Code CLI not found on PATH. "
            "Install with: npm install -g @anthropic-ai/claude-code"
        )
    if not (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or os.environ.get("ANTHROPIC_API_KEY")):
        return False, (
            "No Claude credentials found. Run `claude setup-token` and set "
            "CLAUDE_CODE_OAUTH_TOKEN (Max subscription auth)."
        )
    return True, "Claude CLI and credentials available"


# Call types reported in the per-run telemetry breakdown. "probe" is kept
# for completeness: the CI auth probe currently runs as a workflow shell
# step, outside this process, so it reports zero here.
CALL_TYPES = ("analysis", "editorial", "probe")

# Envelope fields that carry error text on a failed call. structured_output
# is deliberately absent: it is model output, never an error message.
_ERROR_TEXT_FIELDS = ("result", "error", "errors", "subtype")

# Max chars of CLI output quoted in exception/log messages. Parsing always
# uses the full, untruncated output.
_LOG_SNIPPET_CHARS = 500


def _empty_bucket() -> Dict[str, Any]:
    return {
        "attempts": 0,
        "errors": 0,
        "subtypes": {},
        "input_tokens": 0,
        "output_tokens": 0,
        "cache_creation_input_tokens": 0,
        "cache_read_input_tokens": 0,
        "total_cost_usd": 0.0,
        "duration_ms": 0,
        "num_turns": 0,
        "models": [],
    }


def _num(value: Any) -> float:
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


class CLITelemetry:
    """Per-run aggregate of every Claude CLI attempt, by call type.

    Every attempt is recorded — retries, error_max_turns failures, timeouts
    and quota hits included — so the numbers reflect real subscription use.
    """

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.by_type: Dict[str, Dict[str, Any]] = {t: _empty_bucket() for t in CALL_TYPES}
        self.quota_hit = False

    def record(
        self,
        call_type: str,
        envelope: Optional[Dict[str, Any]] = None,
        *,
        failed: bool = False,
        outcome: Optional[str] = None,
    ) -> None:
        bucket = self.by_type.setdefault(call_type, _empty_bucket())
        bucket["attempts"] += 1
        if failed:
            bucket["errors"] += 1

        envelope = envelope if isinstance(envelope, dict) else {}
        subtype = outcome or envelope.get("subtype") or "unknown"
        bucket["subtypes"][subtype] = bucket["subtypes"].get(subtype, 0) + 1

        usage = envelope.get("usage") or {}
        if isinstance(usage, dict):
            for key in (
                "input_tokens",
                "output_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
            ):
                bucket[key] += int(_num(usage.get(key)))
        bucket["total_cost_usd"] = round(
            bucket["total_cost_usd"] + _num(envelope.get("total_cost_usd")), 6
        )
        bucket["duration_ms"] += int(_num(envelope.get("duration_ms")))
        bucket["num_turns"] += int(_num(envelope.get("num_turns")))

        model_usage = envelope.get("modelUsage") or {}
        if isinstance(model_usage, dict) and model_usage:
            bucket["models"] = sorted(set(bucket["models"]) | {str(m) for m in model_usage})

    def totals(self) -> Dict[str, Any]:
        total = _empty_bucket()
        models: set = set()
        for bucket in self.by_type.values():
            for key, value in bucket.items():
                if key == "subtypes":
                    for sub, n in value.items():
                        total["subtypes"][sub] = total["subtypes"].get(sub, 0) + n
                elif key == "models":
                    models.update(value)
                elif key == "total_cost_usd":
                    total[key] = round(total[key] + value, 6)
                else:
                    total[key] += value
        total["models"] = sorted(models)
        return total

    def as_dict(self) -> Dict[str, Any]:
        return {
            "totals": self.totals(),
            "by_call_type": {k: dict(v) for k, v in self.by_type.items()},
            "quota_hit": self.quota_hit,
        }

    def summary_line(self) -> str:
        t = self.totals()
        per_type = ", ".join(
            f"{name}={bucket['attempts']}" for name, bucket in self.by_type.items()
        )
        return (
            f"Claude CLI usage: {t['attempts']} calls ({per_type}; {t['errors']} failed), "
            f"input={t['input_tokens']} output={t['output_tokens']} "
            f"cache_write={t['cache_creation_input_tokens']} "
            f"cache_read={t['cache_read_input_tokens']} tokens, "
            f"cost_usd={t['total_cost_usd']:.4f}, "
            f"models={', '.join(t['models']) or 'none reported'}"
            + (", quota exhausted" if self.quota_hit else "")
        )


# Per-run aggregate shared by every caller (one pipeline run per process).
telemetry = CLITelemetry()


def _detect_quota_exhaustion(text: str) -> bool:
    lowered = text.lower()
    return any(marker in lowered for marker in _QUOTA_MARKERS)


def _error_text(envelope: Optional[Dict[str, Any]], stdout: str, stderr: str) -> str:
    """Collect the text of a FAILED call that may name a quota stop.

    Only error-carrying envelope fields and stderr are considered; when
    stdout is not a JSON envelope it is a raw CLI error message, so it is
    included too. structured_output is never inspected.
    """
    parts: List[str] = [stderr]
    if envelope is not None and envelope.get("subtype") == "error_max_turns":
        # The model ran out of turns: never a quota stop, and the envelope
        # may still carry model-written text.
        return stderr
    if envelope is None:
        parts.append(stdout)
    else:
        for field in _ERROR_TEXT_FIELDS:
            value = envelope.get(field)
            if value:
                parts.append(value if isinstance(value, str) else json.dumps(value))
    return "\n".join(parts)


def _snippet(text: str) -> str:
    return text.strip()[:_LOG_SNIPPET_CHARS]


def _describe_envelope(envelope: Dict[str, Any]) -> str:
    detail = (
        f"subtype={envelope.get('subtype')}, is_error={envelope.get('is_error')}, "
        f"num_turns={envelope.get('num_turns')}, duration_ms={envelope.get('duration_ms')}, "
        f"total_cost_usd={envelope.get('total_cost_usd')}, "
        f"models={sorted((envelope.get('modelUsage') or {}).keys())}"
    )
    result = envelope.get("result")
    if envelope.get("is_error") and isinstance(result, str) and result:
        detail += f", result={_snippet(result)!r}"
    return detail


async def _invoke(
    prompt: str, args: list, timeout: int, call_type: str = "analysis"
) -> Dict[str, Any]:
    """Run the CLI once, returning the parsed top-level JSON envelope.

    Every attempt is recorded in `telemetry`, whatever its outcome.
    """
    proc = await asyncio.create_subprocess_exec(
        "claude",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(input=prompt.encode("utf-8")),
            timeout=timeout,
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        telemetry.record(call_type, failed=True, outcome="timeout")
        raise ClaudeCLIError(f"Claude CLI timed out after {timeout}s")
    except asyncio.CancelledError:
        # Caller gave up (e.g. pipeline exiting early): don't leave the
        # CLI running and spending subscription quota.
        if proc.returncode is None:
            proc.kill()
            await proc.wait()
        telemetry.record(call_type, failed=True, outcome="cancelled")
        raise

    out_text = stdout.decode("utf-8", errors="replace")
    err_text = stderr.decode("utf-8", errors="replace")

    # Parse the full stdout — never a truncated copy — so usage/modelUsage
    # survive even on failed calls.
    envelope: Optional[Dict[str, Any]] = None
    try:
        parsed = json.loads(out_text)
        if isinstance(parsed, dict):
            envelope = parsed
    except json.JSONDecodeError:
        pass

    failed = proc.returncode != 0 or bool(envelope and envelope.get("is_error"))
    # Every call runs with --json-schema, so a "successful" envelope with no
    # structured_output is a failed attempt too (run_structured_prompt
    # retries it); count it as an error so telemetry matches the retries.
    missing_structured = (
        envelope is not None
        and not failed
        and not isinstance(envelope.get("structured_output"), (dict, list))
    )
    if envelope is None:
        outcome: Optional[str] = "no_envelope"
    elif missing_structured:
        outcome = "missing_structured_output"
    else:
        outcome = None
    telemetry.record(
        call_type,
        envelope,
        failed=failed or envelope is None or missing_structured,
        outcome=outcome,
    )

    if envelope is not None:
        logger.debug(f"Claude CLI {call_type} call: {_describe_envelope(envelope)}")

    if failed and _detect_quota_exhaustion(_error_text(envelope, out_text, err_text)):
        telemetry.quota_hit = True
        raise ClaudeQuotaExhausted(
            "Claude subscription usage window exhausted; stopping until it resets"
        )

    if proc.returncode != 0:
        detail = (
            _describe_envelope(envelope)
            if envelope is not None
            else (_snippet(err_text) or _snippet(out_text))
        )
        if envelope is not None and err_text.strip():
            detail += f"; stderr={_snippet(err_text)!r}"
        raise ClaudeCLIError(f"Claude CLI exited {proc.returncode}: {detail}")

    if envelope is None:
        raise ClaudeCLIError(
            f"Claude CLI returned non-JSON output; head={out_text[:300]!r}"
        )
    return envelope


async def run_structured_prompt(
    prompt: str,
    schema: Dict[str, Any],
    model: Optional[str] = None,
    timeout: Optional[int] = None,
    max_turns: int = 2,
    call_type: str = "analysis",
    on_attempt: Optional[Callable[[], None]] = None,
) -> Dict[str, Any]:
    """Run one headless Claude prompt and return schema-conforming output.

    Uses `claude -p --output-format json --json-schema` so the CLI enforces
    the schema and returns the result in the envelope's `structured_output`
    field. Retries once on a malformed/missing structured_output, then
    raises ClaudeCLIError. ClaudeQuotaExhausted is never retried.

    `call_type` labels the attempts in the run telemetry; `on_attempt` is
    called once per CLI invocation (retries included) so callers can count
    every subscription message actually spent.
    """
    from crawler.config.settings import settings

    model = model or settings.claude_code_model
    timeout = timeout or settings.claude_cli_timeout

    args = [
        "-p",
        "--output-format", "json",
        "--json-schema", json.dumps(schema),
        "--model", model,
        "--max-turns", str(max_turns),
    ]

    last_error: Optional[Exception] = None
    for attempt in (1, 2):
        if on_attempt is not None:
            on_attempt()
        try:
            envelope = await _invoke(prompt, args, timeout, call_type)
        except ClaudeQuotaExhausted:
            raise
        except ClaudeCLIError as e:
            last_error = e
            logger.warning(f"Claude CLI attempt {attempt} failed: {e}")
            continue

        structured = envelope.get("structured_output")
        if isinstance(structured, (dict, list)):
            return structured

        last_error = ClaudeCLIError(
            f"Claude CLI envelope missing structured_output ({_describe_envelope(envelope)})"
        )
        logger.warning(f"Claude CLI attempt {attempt}: {last_error}")

    raise last_error if last_error else ClaudeCLIError("Claude CLI failed with no diagnostic")
