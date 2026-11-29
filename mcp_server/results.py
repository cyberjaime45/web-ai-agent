"""Outcome and result of an execution, read from the report its run wrote.

Nothing here parses console output. ``summary.json`` and ``test_cases.json``
are the Web Agent's own structured report (docs/REPORTS.md); this module
projects them onto the MCP contract and decides the one thing the report does
not say by itself: whether the *execution* worked.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from dotenv import dotenv_values

from app.flow.placeholders import is_sensitive

from mcp_server.models import (
    CaseOutcome,
    ErrorCode,
    ErrorInfo,
    ExecutionState,
    Exploration,
    Failure,
    FailureEvidence,
    Finding,
    ReportFiles,
    Totals,
)

_COMPLETED = frozenset({"passed", "passed_with_warnings", "failed", "no_tests"})   # no_tests: ran, executed nothing
_MAX_TEXT = 2000        # a message is evidence, not a log: the full text stays in the report
_MAX_TESTS = 500
_MAX_WARNINGS = 50


def read_json(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def tail(path: Path, lines: int = 40) -> list[str]:
    """The last lines of a log file, for an error's debugging details."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            return [line.rstrip("\n") for line in deque(fh, maxlen=lines)]
    except OSError:
        return []


_MASK = "******"
_MAX_LOG_LINE = 2000                # characters of one line: a page dumped on one line is cut


# Model keys a client handed with a run (``run_flow``/``explore_page`` ``llm``): masked as the agent's own
# credentials are, for as long as this server lives. In memory only.
_HANDED_KEYS: set[str] = set()


def key_digest(key: str) -> str:
    """What a run's record keeps of the model key it was handed: enough to tell later whether this server holds
    that key (and so can mask it), nothing a key could be had from."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def remember_handed(key: str) -> None:
    if len(key) >= 4:
        _HANDED_KEYS.add(key)


def without_handed(value: Any) -> Any:
    """*value* (a result as plain data) with every model key a client handed masked wherever it is text."""
    if isinstance(value, str):
        for key in sorted(_HANDED_KEYS, key=len, reverse=True):
            value = value.replace(key, _MASK)
        return value
    if isinstance(value, dict):
        return {name: without_handed(item) for name, item in value.items()}
    if isinstance(value, list):
        return [without_handed(item) for item in value]
    return value


def can_mask(digest: str) -> bool:
    """Whether the key a run was handed is one this server holds now: handed with that run, or with a later one
    (an orchestrator hands the same key with every run, so a restarted server learns it again at the next)."""
    return any(key_digest(key) == digest for key in _HANDED_KEYS)


def credential_values(project_root: Path | None) -> list[str]:
    """What to mask in console output: the values this Web Agent holds for variables whose names mark them as
    credentials (``is_sensitive``: PASSWORD, SECRET, KEY, TOKEN) — its own environment and the .env its runs load
    — as written, as a URL carries them, and line by line when a value spans lines (a private key). Longest
    first, so a value that contains another is masked whole. Read when asked, never kept. A credential under
    another name, or one shown transformed some other way, is not known here and is not masked."""
    held: dict[str, str | None] = dict(os.environ)
    if project_root is not None:
        held = {**dotenv_values(project_root / ".env"), **held}
    found: set[str] = {form for key in _HANDED_KEYS for form in (key, quote(key, safe=""), quote_plus(key))}
    for name, value in held.items():
        if not value or len(value) < 4 or not is_sensitive(name):
            continue
        found |= {value, quote(value, safe=""), quote_plus(value)}
        if "\n" in value:              # a line of output holds a line of it at most
            found |= {line.strip() for line in value.splitlines() if len(line.strip()) >= 8}
    return sorted(found, key=len, reverse=True)


def masked(line: str, values: list[str]) -> str:
    for value in values:
        line = line.replace(value, _MASK)
    return line if len(line) <= _MAX_LOG_LINE else line[:_MAX_LOG_LINE] + " …[cut]"


def safe_tail(console_log: Path, *, secret_run: bool, project_root: Path | None, lines: int = 40) -> list[str]:
    """The console's last lines for an error's details: none for a run that was handed secrets (nothing here can
    tell their values from the rest), the agent's own credentials masked otherwise, none when they cannot be read
    to mask."""
    if secret_run:
        return []
    try:
        values = credential_values(project_root)
    except (OSError, ValueError):
        return []
    return [masked(line, values) for line in tail(console_log, lines)]


def log_tail(path: Path, lines: int) -> tuple[list[str], bool]:
    """``(the last *lines* lines of a log, whether it has more before them)``; nothing when it cannot be read."""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            kept = deque(fh, maxlen=lines + 1)
    except OSError:
        return [], False
    more = len(kept) > lines
    return [line.rstrip("\n") for line in list(kept)[-lines:]], more


def _clip(text: Any) -> str:
    text = "" if text is None else str(text)
    return text if len(text) <= _MAX_TEXT else text[:_MAX_TEXT] + " …[truncated]"


# ── Did the execution work? ──────────────────────────────────────────────────

def judge(report_dir: Path, console_log: Path, exit_code: int | None, *,
          timed_out: bool, cancelled: bool, timeout_seconds: float, secret_run: bool = False,
          project_root: Path | None = None) -> tuple[ExecutionState, ErrorInfo | None]:
    """The final state of a finished run.

    COMPLETED means the Web Agent ran the flow and reported on it — failed
    tests included. Everything else means it did not get that far.
    """
    details = {"exit_code": exit_code, "console_log": str(console_log)}
    if timed_out:
        return ExecutionState.TIMED_OUT, ErrorInfo(
            code=ErrorCode.EXECUTION_TIMEOUT,
            message=f"The execution was stopped after {timeout_seconds:g} seconds.", details=details)
    if cancelled:
        return ExecutionState.CANCELLED, None

    summary = read_json(report_dir / "summary.json")
    if summary is None:
        return ExecutionState.FAILED, ErrorInfo(
            code=ErrorCode.WEB_AGENT_ERROR,
            message=f"The Web Agent exited with code {exit_code} without writing a report.",
            details={**details, "console_tail": safe_tail(console_log, secret_run=secret_run, project_root=project_root)})

    status = summary.get("status")
    if status not in _COMPLETED:
        return ExecutionState.FAILED, ErrorInfo(
            code=ErrorCode.WEB_AGENT_ERROR,
            message=f"The Web Agent reported the run as {status!r}: it did not complete normally.",
            details={**details, "console_tail": safe_tail(console_log, secret_run=secret_run, project_root=project_root)})

    tests = (read_json(report_dir / "test_cases.json") or {}).get("tests") or []
    broken = [t for t in tests if _kind(t) == "execution_error"]
    if broken and not any(t.get("steps") for t in tests):
        # Nothing ran a single step: the flow never started (browser, setup).
        message = _clip(((broken[0].get("error") or {}).get("message")) or "no step was executed")
        return ExecutionState.FAILED, ErrorInfo(
            code=ErrorCode.WEB_AGENT_ERROR,
            message=f"The flow could not start: {message}",
            details={**details, "console_tail": safe_tail(console_log, secret_run=secret_run, project_root=project_root)})
    return ExecutionState.COMPLETED, None


# ── Result ───────────────────────────────────────────────────────────────────

def _failed_leaf(steps: list[dict]) -> dict | None:
    """The step where a test failed: the last failed step that is not a group
    holding another failed step."""
    failed = [s for s in steps if s.get("status") == "failed"]
    parents = {s.get("parent") for s in failed}
    leaves = [s for s in failed if s.get("id") not in parents]
    return leaves[-1] if leaves else None


def _kind(test: dict) -> str | None:
    if test.get("status") not in ("failed", "error"):
        return None
    if test.get("status") == "failed" and _failed_leaf(test.get("steps") or []):
        return "test_failure"
    return "execution_error"


def _absolute(report_dir: Path, rel: str | None) -> str | None:
    return str((report_dir / rel).resolve()) if rel else None


def _evidence(report_dir: Path, test: dict, step: dict | None) -> FailureEvidence | None:
    ev = (step or {}).get("evidence") or {}
    artifacts = test.get("artifacts") or {}
    shots = [p for p in (ev.get("screenshots") or {}).values() if p] \
        or [s.get("path") for s in artifacts.get("screenshots") or [] if s.get("path")]
    trace = ev.get("trace") or artifacts.get("trace")
    if not (ev or shots or trace):
        return None
    return FailureEvidence(
        url=ev.get("url") or "", title=ev.get("title") or "",
        screenshots=[p for rel in shots if (p := _absolute(report_dir, rel))],
        trace=_absolute(report_dir, trace),
        layers={str(k): str(v) for k, v in (ev.get("layers") or {}).items()},
    )


def _failure(report_dir: Path, test: dict) -> Failure:
    step = _failed_leaf(test.get("steps") or [])
    error = test.get("error") or {}
    diagnosis = ((step or {}).get("evidence") or {}).get("diagnosis") or {}
    return Failure(
        test=test.get("name") or "", file=test.get("file") or "",
        kind=_kind(test) or "execution_error",
        step=(step or {}).get("name"),
        message=_clip((step or {}).get("error") or error.get("message")),
        likely_cause={k: diagnosis[k] for k in ("verdict", "summary") if diagnosis.get(k)} or None,
        evidence=_evidence(report_dir, test, step),
    )


_MAX_GENERATED = 60_000


def _steps(nodes: list[dict]):
    """Every step record, nested groups included."""
    for node in nodes:
        yield node
        yield from _steps(node.get("steps") or [])


def _exploration(tests: list[dict], report_dir: Path) -> dict[str, Any] | None:
    """What inspect_page and test_page recorded on their steps: the observation,
    the facts of the autonomous run, and the generated draft flow."""
    observation: dict[str, Any] = {}
    agent: dict[str, Any] = {}
    generated: str | None = None
    for test in tests:
        for step in _steps(test.get("steps") or []):
            data = step.get("agent") or {}
            if data.get("observation") and not observation:
                observation = data["observation"]
            if "page_type" in data and "actions" in data:
                agent = data
            files = (step.get("evidence") or {}).get("files") or {}
            generated = files.get("generated flow") or data.get("generated") or generated
    if not observation and not agent:
        return None
    draft = None
    if generated:
        path = Path(generated) if Path(generated).is_absolute() else report_dir / generated   # report-relative
        try:
            draft = {"path": str(path), "content": path.read_text(encoding="utf-8")[:_MAX_GENERATED]}
        except OSError:
            draft = {"path": str(path)}
    return {
        "url": observation.get("url", ""), "title": observation.get("title", ""),
        "page_type": observation.get("page_type") or agent.get("page_type", ""),
        "observation": observation, "components": agent.get("components") or [],
        "assertions": agent.get("assertions") or [], "actions": agent.get("actions") or [],
        "generated_flow": draft,
    }


def build_result(report_dir: Path) -> dict[str, Any] | None:
    """What the report says, as contract fields — or None when there is no report."""
    summary = read_json(report_dir / "summary.json")
    if summary is None:
        return None
    tests = (read_json(report_dir / "test_cases.json") or {}).get("tests") or []
    totals = summary.get("totals") or {}
    environment = summary.get("environment") or {}

    warnings = [
        Finding(test=t.get("name") or "", check=w.get("check") or "",
                detail=_clip(w.get("detail")), severity=w.get("severity") or "")
        for t in tests for w in t.get("warnings") or []
    ]
    existing = {name: path for name in ("report.html", "summary.json", "test_cases.json", "junit.xml")
                if (path := report_dir / name).is_file()}
    exploration = _exploration(tests, report_dir)
    return {
        **({"exploration": Exploration(**exploration)} if exploration else {}),
        "verdict": summary.get("status"),
        "headline": summary.get("headline"),
        "summary": Totals(**{k: totals[k] for k in Totals.model_fields if k in totals}),
        "tests": [
            CaseOutcome(name=t.get("name") or "", file=t.get("file") or "", status=t.get("status") or "",
                        profile=(t.get("profile") or {}).get("name") or "",
                        duration_ms=t.get("duration_ms") or 0.0, retried=bool(t.get("retries")))
            for t in tests[:_MAX_TESTS]
        ],
        "failures": [_failure(report_dir, t) for t in tests if _kind(t)],
        "warnings": warnings[:_MAX_WARNINGS],
        "healed_steps": sum(len(t.get("healings") or []) for t in tests),
        "report": ReportFiles(
            html=str(existing["report.html"]) if "report.html" in existing else None,
            summary_json=str(existing["summary.json"]) if "summary.json" in existing else None,
            test_cases_json=str(existing["test_cases.json"]) if "test_cases.json" in existing else None,
            junit=str(existing["junit.xml"]) if "junit.xml" in existing else None,
        ),
        "run": {
            "run_id": summary.get("run_id"),
            "created_at": summary.get("created_at"),
            "browser": environment.get("browser"),
            "headless": environment.get("headless"),
            "web_agent_version": environment.get("framework"),
            "playwright": environment.get("playwright"),
            "warnings_total": len(warnings),
        },
    }
