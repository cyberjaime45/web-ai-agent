"""The Web Agent MCP: the Web Agent's runtime and flow authoring, as tools.

    list_flows             what can be run, and against which environments
    run_flow               start one flow against one environment → execution id
    get_status             where an execution is
    get_result             what it found: totals, failures with evidence, report files
    get_logs               the last lines it printed, credentials masked
    cancel_execution       stop it
    describe_capabilities  the actions, skills and flow format a flow may use
    get_flow               a flow's content and catalog entry
    validate_flow          parse and lint flow text without saving it
    save_flow              validate and write a flow under the flows folder
    explore_page           an execution that inspects a page and drafts a flow
    find_execution         the execution a start made, for a client that lost the answer

The tools validate and delegate — the catalog reads flows with the Web
Agent's parser, the execution manager runs them with the Web Agent's pytest
entry point, results come from the Web Agent's report. There is no shell,
no file access and no code execution behind any of them.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import re
import sys
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from app.browser.profiles import (
    BUILTIN as PROFILES,  # also loads .env, as every entry point does
)
from app.flow import selection
from app.flow.placeholders import is_sensitive
from app.layers.providers import PROVIDERS as LLM_PROVIDERS
from mcp_server import authoring, results
from mcp_server.catalog import Catalog, load_environments
from mcp_server.config import AdapterConfig, ConfigError, load_config
from mcp_server.executions import Execution, ExecutionManager
from mcp_server.models import (
    Capabilities,
    ErrorCode,
    ErrorInfo,
    ExecutionLogs,
    ExecutionResult,
    ExecutionState,
    ExecutionStatus,
    FlowCatalog,
    FlowDocument,
    Progress,
    ValidationResult,
)
from mcp_server.starts import StartRefused

logger = logging.getLogger("web_agent.mcp")

# Reads, as MCP says them: JANUS lists a tool that says nothing as destructive (janus.mcp_provider)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True)
# changes nothing outside this agent: it may close the id of a start that never arrived
LOOKUP = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True)

_INSTRUCTIONS = (
    "The Web Agent MCP: the interface to the Web Agent, which runs Markdown test flows in a real browser. Call list_flows to see the flows "
    "and the environments each may run against, run_flow to start one, get_status until the status "
    "is COMPLETED, FAILED, CANCELLED or TIMED_OUT, then get_result. A COMPLETED execution may still "
    "contain failed tests: read the result. FAILED means the Web Agent itself could not run the flow; "
    "get_logs gives the last lines the run printed. "
    "To write a flow: describe_capabilities for the actions and format, explore_page to inspect a page "
    "and get a draft, validate_flow, then save_flow."
)
_TOOLS = ["list_flows", "run_flow", "get_status", "get_result", "cancel_execution", "get_logs",
          "describe_capabilities", "get_flow", "validate_flow", "save_flow", "explore_page", "find_execution"]
_MAX_LOG_LINES = 500
_MAX_METADATA = 20
_MAX_LABEL = 256
_MAX_INPUTS = 20
_INPUT_NAME_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")


def _error(code: ErrorCode, message: str, **details) -> ErrorInfo:
    return ErrorInfo(code=code, message=message, details=details)


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def _metadata(raw: dict[str, str] | None) -> dict[str, str]:
    """Free-form labels from the caller, kept small and as text. The id of the start is always among them: it is
    what the run is found by."""
    labels = sorted((raw or {}).items(), key=lambda label: label[0] != "dispatch_id")
    return {str(k)[:64]: str(v)[:_MAX_LABEL] for k, v in labels[:_MAX_METADATA]}


def _status(execution: Execution) -> ExecutionStatus:
    progress = None
    if (data := results.read_json(execution.progress_file)) and data.get("total"):
        progress = Progress(completed=int(data.get("completed") or 0), total=int(data["total"]),
                            current=data.get("current"))
    end = execution.finished_at or time.time()
    return ExecutionStatus(
        execution_id=execution.execution_id, status=execution.state, flow=execution.flow_id,
        environment=execution.environment, created_at=_iso(execution.created_at),
        started_at=_iso(execution.started_at), finished_at=_iso(execution.finished_at),
        elapsed_seconds=round(end - execution.started_at, 1) if execution.started_at else None,
        progress=progress, error=execution.error_info(),
    )


def _bad_inputs(inputs: dict[str, str] | None, *, secrets: bool = False) -> str | None:
    """Why *inputs* cannot be accepted, or None. Credential-like names belong in
    `secrets`, which reach the run and nothing else; the rest are inputs."""
    what = "secret" if secrets else "input"
    if not inputs:
        return None
    if len(inputs) > _MAX_INPUTS:
        return f"at most {_MAX_INPUTS} {what}s"
    for name, value in inputs.items():
        if not _INPUT_NAME_RE.match(name):
            return f"{what} {name!r}: a name is upper-case letters, digits and underscores"
        if is_sensitive(name) and not secrets:
            return f"input {name!r}: credentials go in `secrets`, not in inputs"
        if not isinstance(value, str) or not value.strip() or len(value) > 2000:
            return f"{what} {name!r}: the value must be a non-empty string"
    return None


_LLM_FIELDS = frozenset({"provider", "model", "effort", "api_key", "base_url"})


def _bad_llm(llm: dict[str, str] | None) -> str | None:
    """Why *llm* (the model a client hands a run) cannot be accepted, or None. An empty provider is "no model"."""
    if llm is None:
        return None
    if not isinstance(llm, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in llm.items()):
        return "it is an object of text values"
    if unknown := sorted(set(llm) - _LLM_FIELDS):
        return f"unknown field {unknown[0]!r} (it takes provider, model, effort, api_key)"
    provider = llm.get("provider", "")
    if not provider:
        return None
    if provider not in LLM_PROVIDERS:
        return f"the Web Agent has no client for provider {provider!r} (it has {', '.join(LLM_PROVIDERS)})"
    for name, most in (("model", 200), ("api_key", 1000)):
        if not llm.get(name, "").strip() or len(llm[name]) > most or "\n" in llm[name]:
            return f"{name} must be one line of text, not empty"
    for name in ("effort", "base_url"):
        if len(llm.get(name, "")) > 500 or "\n" in llm.get(name, ""):
            return f"{name} must be one short line of text"
    return None


def _clean_llm(llm: dict[str, str] | None) -> dict[str, str] | None:
    """What a checked *llm* is kept as: nothing but the provider when it says "no model" (a key that came with
    it goes nowhere), else the provider, model and key without surrounding blanks."""
    if llm is None:
        return None
    if not llm.get("provider"):
        return {"provider": ""}
    return {"provider": llm["provider"], "model": llm["model"].strip(), "api_key": llm["api_key"].strip()}


_PLACEHOLDER_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,99}$")
_MOST_WITHHELD = 100
# what the run itself is started with: withholding one would empty it for the run
_NOT_WITHHELD = frozenset({"PATH", "HOME", "USER", "SHELL", "LANG", "TMPDIR", "VIRTUAL_ENV", "ENVIRONMENT", "REPORT_DIR",
                           "BUILD_NAME", "TRACE", "HEADLESS", "RUNNING_MODE", "BROWSER", "PROFILE", "AI_PROVIDER",
                           "RERUN_FAILED", "ORACLE", "REPORT_REDACT", "CI"})


def _bad_names(names: list[str] | None) -> str | None:
    """Why *names* cannot be withheld, or None: each is a placeholder's name, as a flow writes it."""
    if names is None:
        return None
    if not isinstance(names, list) or len(names) > _MOST_WITHHELD:
        return f"a list of at most {_MOST_WITHHELD} placeholder names"
    for name in names:
        if not isinstance(name, str) or not _PLACEHOLDER_NAME.match(name):
            return f"{str(name)[:40]!r} is not a placeholder name (upper-case letters, digits, underscores)"
        if name in _NOT_WITHHELD or name.startswith(("WEB_AGENT_", "PYTHON", "PLAYWRIGHT_", "UV_")):
            return f"{name!r} is the run's own setting, not a flow's placeholder"
    return None


def _recovered(task: asyncio.Task[list[str]]) -> None:
    """What the start-up recovery came to, in the log: it runs beside the server and nobody awaits it."""
    if task.cancelled():
        return
    if (problem := task.exception()) is not None:
        logger.error("recovering the runs an earlier server left failed: %s: %s", type(problem).__name__, problem)
    elif closed := task.result():
        logger.info("closed %d run(s) an earlier server left unfinished: %s", len(closed), ", ".join(closed))


def build_server(config: AdapterConfig) -> FastMCP:
    load_environments(config.environments_file, config.extra_environments_file)   # fail at start if unreadable
    catalog = Catalog(config)
    manager = ExecutionManager(config)

    @asynccontextmanager
    async def lifespan(_: FastMCP) -> AsyncIterator[None]:
        # runs a killed server left going are stopped while this one already answers: a start is never held up
        # by them (each gets a moment to write its report first)
        recovering = asyncio.create_task(manager.recover(), name="recover-orphans")
        recovering.add_done_callback(_recovered)
        try:
            yield
        finally:
            recovering.cancel()
            await asyncio.gather(recovering, return_exceptions=True)
            await manager.shutdown()

    server = FastMCP("web-agent-mcp", instructions=_INSTRUCTIONS, lifespan=lifespan)

    @server.tool(annotations=READ_ONLY)
    async def list_flows(environment: str | None = None, markers: str | None = None) -> FlowCatalog:
        """List the test flows this Web Agent can run and the environments it knows.

        Each flow names the sites it opens and the environments it may run
        against. Pass `environment` to list only the flows runnable there.
        `markers` is a pytest `-m` expression over each flow's `flow_markers`
        (its file-wide markers) — `smoke`, `smoke and non_destructive`, `regression or smoke`,
        `not regression` — the same selection `pytest -m` makes; run the flows
        it returns with run_flow. An unregistered marker name is an error;
        `deselected` lists the flow ids the expression left out.
        """
        entries, unavailable = catalog.list()
        flows = [e.info for e in entries]
        deselected: list[str] = []
        if expression := (markers or "").strip():
            known = selection.markers_from_ini(config.project_root / "pytest.ini")
            try:
                compiled = selection.compile_selection(expression, known)
            except selection.SelectionError as exc:
                return FlowCatalog(environments=catalog.environment_infos(), error=_error(
                    ErrorCode.INVALID_REQUEST, str(exc), known=known))
            deselected = [f.id for f in flows if not selection.matches(compiled, f.flow_markers)]
            flows = [f for f in flows if f.id not in deselected]
        if environment is not None:
            env = catalog.environment(environment)
            if env is None:
                return FlowCatalog(environments=catalog.environment_infos(), error=_error(
                    ErrorCode.INVALID_REQUEST, f"Unknown environment {environment!r}.",
                    known=[e.name for e in catalog.environment_infos()]))
            flows = [f for f in flows if env.name in f.environments]
        return FlowCatalog(flows=flows, environments=catalog.environment_infos(), unavailable=unavailable,
                           selection=expression, deselected=deselected)

    @server.tool()
    async def run_flow(flow: str, environment: str, profile: str | None = None,
                       metadata: dict[str, str] | None = None,
                       inputs: dict[str, str] | None = None,
                       secrets: dict[str, str] | None = None,
                       withhold: list[str] | None = None,
                       llm: dict[str, str] | None = None) -> ExecutionStatus:
        """Start one flow against one environment. Returns at once with an execution id.

        `flow` is a flow id from list_flows; `environment` must be one the flow
        may run against. `profile` is `desktop` or `mobile` (default: the flow's
        own setting). `metadata` is free-form labels kept with the execution,
        for example `requested_by` and `task_id`. `inputs` are values for the
        flow's `{NAME}` placeholders for this run — its `inputs` from list_flows,
        typically the URL of the application in that environment; the
        environment must own the sites they point at. `secrets` are values for
        the flow's credential placeholders ({APP_PASSWORD}…) for this run: they
        reach the run as environment variables and are never stored or logged;
        the report masks them as any sensitive placeholder, and a run that is
        given any keeps no Playwright trace (a trace records what is typed).
        `withhold` names placeholders this run must not fill from the Web
        Agent's own environment or .env: an orchestrator that brokers
        credentials lists the ones it hands no value for, and a step that uses
        one then fails saying so instead of signing in with a value the
        orchestrator never released. `llm` is the model an orchestrator
        decides for this run: `provider` (openai, gemini or anthropic), `model`
        and `api_key`, used in place of the Web Agent's own AI_PROVIDER,
        LLM_MODEL and LLM_KEY for this run and kept nowhere; an empty
        `provider` runs it without a model. Left out, the Web Agent's own
        configuration applies. A start whose `metadata.dispatch_id` was sent
        before runs nothing: it answers with the execution it made then.
        """
        if problem := _bad_llm(llm):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid llm: {problem}."))
        if problem := _bad_inputs(inputs):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid inputs: {problem}."))
        if problem := _bad_inputs(secrets, secrets=True):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid secrets: {problem}."))
        if problem := _bad_names(withhold):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid withhold: {problem}."))
        entry = catalog.get(flow, inputs)
        if entry is None:
            return ExecutionStatus(error=_error(
                ErrorCode.INVALID_REQUEST, f"Unknown flow {flow!r}. Use a flow id from list_flows."))
        env = catalog.environment(environment)
        if env is None:
            return ExecutionStatus(flow=entry.info.id, error=_error(
                ErrorCode.INVALID_REQUEST, f"Unknown environment {environment!r}.",
                known=[e.name for e in catalog.environment_infos()]))
        if not catalog.enabled(env):
            return ExecutionStatus(flow=entry.info.id, environment=env.name, error=_error(
                ErrorCode.ENVIRONMENT_NOT_ALLOWED,
                f"Environment {env.name!r} is a production environment and is not enabled on this server."))
        if env.name not in entry.info.environments:
            unset = [n for n in entry.info.site_inputs if n not in (inputs or {})]
            return ExecutionStatus(flow=entry.info.id, environment=env.name, error=_error(
                ErrorCode.INVALID_REQUEST,
                f"Flow {entry.info.id!r} does not run against {env.name!r}: it opens "
                f"{', '.join(entry.info.hosts) or 'no known site'}"
                + (f" and needs inputs for {', '.join(unset)}" if unset else "") + ".",
                flow_hosts=entry.info.hosts, flow_environments=entry.info.environments,
                flow_inputs=entry.info.inputs))
        if profile is not None and profile not in PROFILES:
            return ExecutionStatus(flow=entry.info.id, environment=env.name, error=_error(
                ErrorCode.INVALID_REQUEST, f"Unknown profile {profile!r}.", known=list(PROFILES)))

        labels = _metadata(metadata)
        try:
            execution = manager.start(
                flow_id=entry.info.id, flow_path=entry.path, environment=env.name,
                hosts=entry.info.hosts, profile=profile,
                label=labels.get("build_name") or f"{entry.info.title} · {env.name}",
                metadata=labels, inputs=inputs, secrets=secrets, withheld=withhold, llm=_clean_llm(llm))
        except StartRefused as exc:
            return ExecutionStatus(flow=entry.info.id, environment=env.name,
                                   error=_error(ErrorCode.INVALID_REQUEST, str(exc)))
        except OSError as exc:
            return ExecutionStatus(flow=entry.info.id, environment=env.name, error=_error(
                ErrorCode.EXECUTION_START_FAILED, f"The execution could not be created: {exc}"))
        return _status(execution)

    @server.tool(annotations=READ_ONLY)
    async def describe_capabilities() -> Capabilities:
        """What a flow may contain: every action keyword with its argument counts
        and meaning, every QA skill with its options, the flow file format, and
        the names (never values) of the <PLACEHOLDER>s this Web Agent can fill.
        Read from the Web Agent itself, so it is always its current version."""
        return authoring.describe(config, _TOOLS)

    @server.tool(annotations=READ_ONLY)
    async def get_flow(flow: str) -> FlowDocument:
        """A flow's Markdown content and its catalog entry (sites, environments, inputs)."""
        entry, content, error = authoring.read(catalog, config, flow)
        if error is not None:
            return FlowDocument(error=error)
        return FlowDocument(info=entry.info, content=content, path=str(entry.path))

    @server.tool(annotations=READ_ONLY)
    async def validate_flow(content: str, flow: str | None = None) -> ValidationResult:
        """Parse and lint flow Markdown without saving it. `flow` is the id it
        would be saved as (components resolve from its folder). `valid` is false
        when a finding is blocking (parse error, unknown step, literal secret,
        missing component); other findings are advice."""
        return authoring.validate(catalog, config, content, flow)

    @server.tool()
    async def save_flow(flow: str, content: str, overwrite: bool = False) -> ValidationResult:
        """Validate, then write the flow under the flows folder as `flow` (for
        example atlas/login.md); it is then listed by list_flows and runnable.
        An existing flow is not replaced unless `overwrite` is true."""
        return authoring.save(catalog, config, flow, content, overwrite)

    @server.tool()
    async def explore_page(url: str, environment: str, depth: int = 1, max_actions: int = 12,
                           profile: str | None = None, metadata: dict[str, str] | None = None,
                           llm: dict[str, str] | None = None) -> ExecutionStatus:
        """Start an execution that opens `url`, inspects the page (controls, forms
        and their fields) and lets test_page try it without submitting anything,
        then drafts a flow. Follow it with get_status; get_result then carries
        `exploration`: the observation, suggested assertions and the draft.
        The environment must own the page's site, as for run_flow. `llm` is the
        model for this exploration, as for run_flow: an empty `provider` keeps
        the planner off; left out, the Web Agent's own configuration applies."""
        if problem := _bad_llm(llm):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid llm: {problem}."))
        if problem := authoring.bad_exploration(url, depth, max_actions):
            return ExecutionStatus(error=_error(ErrorCode.INVALID_REQUEST, f"Invalid exploration: {problem}."))
        env = catalog.environment(environment)
        if env is None:
            return ExecutionStatus(error=_error(
                ErrorCode.INVALID_REQUEST, f"Unknown environment {environment!r}.",
                known=[e.name for e in catalog.environment_infos()]))
        if not catalog.enabled(env):
            return ExecutionStatus(environment=env.name, error=_error(
                ErrorCode.ENVIRONMENT_NOT_ALLOWED,
                f"Environment {env.name!r} is a production environment and is not enabled on this server."))
        text = authoring.explore_markdown(url, depth, max_actions,
                                          no_ai=None if llm is None else not llm.get("provider"))
        try:
            entry = catalog.describe_text("exploration.md", text)
        except Exception as exc:                                     # noqa: BLE001 — the text is ours
            return ExecutionStatus(error=_error(ErrorCode.WEB_AGENT_ERROR, f"Exploration flow invalid: {exc}"))
        if env.name not in entry.info.environments:
            return ExecutionStatus(environment=env.name, error=_error(
                ErrorCode.INVALID_REQUEST,
                f"{url} is not a site of environment {env.name!r} (it opens {', '.join(entry.info.hosts) or '?'}).",
                flow_hosts=entry.info.hosts))
        if profile is not None and profile not in PROFILES:
            return ExecutionStatus(environment=env.name, error=_error(
                ErrorCode.INVALID_REQUEST, f"Unknown profile {profile!r}.", known=list(PROFILES)))
        if not config.executions_dir.is_relative_to(config.project_root):
            return ExecutionStatus(error=_error(
                ErrorCode.EXECUTION_START_FAILED,
                "Explorations need WEB_AGENT_MCP_EXECUTIONS_DIR inside the Web Agent project."))
        labels = _metadata(metadata)
        try:
            execution = manager.start(
                flow_id="exploration", flow_path=None, flow_text=text, environment=env.name,
                hosts=entry.info.hosts, profile=profile, label=labels.get("build_name") or f"Exploration · {url}",
                metadata=labels, llm=_clean_llm(llm))
        except StartRefused as exc:
            return ExecutionStatus(environment=env.name, error=_error(ErrorCode.INVALID_REQUEST, str(exc)))
        except OSError as exc:
            return ExecutionStatus(error=_error(
                ErrorCode.EXECUTION_START_FAILED, f"The execution could not be created: {exc}"))
        return _status(execution)

    @server.tool(annotations=LOOKUP)
    async def find_execution(dispatch_id: str) -> ExecutionStatus:
        """The execution a start made, by the `metadata.dispatch_id` run_flow or explore_page was sent with: for a
        client that lost the answer. Error EXECUTION_NOT_FOUND with `details.started` false: that start never
        arrived, and is refused if it still does."""
        if not dispatch_id:
            return ExecutionStatus(error=_error(
                ErrorCode.INVALID_REQUEST, "find_execution needs the dispatch_id a start was sent with."))
        try:
            start, execution = manager.find(dispatch_id[:_MAX_LABEL])         # as ``_metadata`` keeps it
        except OSError as exc:
            return ExecutionStatus(error=_error(ErrorCode.WEB_AGENT_ERROR, f"It cannot be told: {exc}"))
        if execution is not None:
            return _status(execution)
        if start.execution_id is None:
            return ExecutionStatus(error=_error(
                ErrorCode.EXECUTION_NOT_FOUND, f"No start {dispatch_id} arrived, and none will be taken under that id "
                "any more: nothing was started.", started=False, dispatch_id=dispatch_id))
        return ExecutionStatus(execution_id=start.execution_id, error=_error(
            ErrorCode.EXECUTION_NOT_FOUND, f"The start {dispatch_id} arrived, and the record of its run "
            f"({start.execution_id}) is gone.", dispatch_id=dispatch_id))

    @server.tool(annotations=READ_ONLY)
    async def get_status(execution_id: str) -> ExecutionStatus:
        """Where an execution is: QUEUED, RUNNING, COMPLETED, FAILED, CANCELLED or TIMED_OUT.

        `progress` counts flows finished out of flows collected, as the test
        runner reports them; it is absent until the run has reported one.
        """
        execution = manager.get(execution_id)
        if execution is None:
            return ExecutionStatus(execution_id=execution_id, error=_error(
                ErrorCode.EXECUTION_NOT_FOUND, f"No execution {execution_id!r}."))
        return _status(execution)

    @server.tool(annotations=READ_ONLY)
    async def get_result(execution_id: str) -> ExecutionResult:
        """The result of a finished execution: test totals, each failure with its
        step, message, likely cause and evidence files, warnings, and the report paths.

        Failed tests are part of a normal result (status COMPLETED). `error` is
        set when the execution itself did not work, or is not finished yet.
        """
        execution = manager.get(execution_id)
        if execution is None:
            return ExecutionResult(execution_id=execution_id, error=_error(
                ErrorCode.EXECUTION_NOT_FOUND, f"No execution {execution_id!r}."))
        base = ExecutionResult(
            execution_id=execution.execution_id, status=execution.state, flow=execution.flow_id,
            environment=execution.environment, hosts=execution.hosts, metadata=execution.metadata)
        if not execution.terminal:
            return base.model_copy(update={"error": _error(
                ErrorCode.RESULT_NOT_AVAILABLE,
                f"Execution {execution.execution_id} is {execution.state.value}; the result is "
                "available once it has finished.")})
        # A stopped or broken run may still have reported what finished before it stopped.
        report = results.build_result(execution.report_dir) or {}
        answer = base.model_copy(update={**report, "error": execution.error_info()})
        if execution.model_key_sha256:      # a model key was handed: should a provider's error have echoed it
            answer = ExecutionResult.model_validate(results.without_handed(answer.model_dump(mode="json")))
        return answer

    @server.tool(annotations=READ_ONLY)
    async def get_logs(execution_id: str, lines: int = 50) -> ExecutionLogs:
        """The last lines the run printed (the test runner's console output), for when the result does not say
        enough: at most 500, a running execution's too. The values of this Web Agent's own credentials (the
        variables named PASSWORD, SECRET, KEY or TOKEN in its environment and its .env) are masked as written
        and as a URL carries them; a credential under another name, or shown transformed, is not. A run that was
        handed `secrets` gives no log: nothing here can tell their values from the rest of the output, so its
        result and report (which mask them) are what there is.
        """
        execution = manager.get(execution_id)
        if execution is None:
            return ExecutionLogs(execution_id=execution_id, error=_error(
                ErrorCode.EXECUTION_NOT_FOUND, f"No execution {execution_id!r}."))
        if manager.output_withheld(execution):
            return ExecutionLogs(execution_id=execution_id, source="console.log", error=_error(
                ErrorCode.RESULT_NOT_AVAILABLE,
                f"Execution {execution_id} was handed credentials, or a model key this server does not hold to "
                "mask (or its record does not say it was not): its console output is not given out. Its result "
                "and its report are what there is."))
        try:
            values = await asyncio.to_thread(results.credential_values, config.project_root)
        except (OSError, ValueError) as exc:        # the .env cannot be read: nothing could be masked, nothing is given
            return ExecutionLogs(execution_id=execution_id, source="console.log", error=_error(
                ErrorCode.RESULT_NOT_AVAILABLE,
                f"The Web Agent's .env could not be read to mask its credentials ({type(exc).__name__}): no "
                "console output is given out."))
        count = max(1, min(int(lines), _MAX_LOG_LINES))
        tail, more = await asyncio.to_thread(results.log_tail, execution.console_log, count)
        return ExecutionLogs(execution_id=execution_id, source="console.log", truncated=more,
                             lines=[results.masked(line, values) for line in tail])

    @server.tool()
    async def cancel_execution(execution_id: str) -> ExecutionStatus:
        """Stop a queued or running execution. The browser is closed with it.

        Returns the execution's status: CANCELLED once stopped. Cancelling a
        finished execution changes nothing and returns its final status.
        """
        execution = await manager.cancel(execution_id)
        if execution is None:
            return ExecutionStatus(execution_id=execution_id, error=_error(
                ErrorCode.EXECUTION_NOT_FOUND, f"No execution {execution_id!r}."))
        return _status(execution)

    return server


def main() -> None:
    # stdout is the MCP channel: every log line goes to stderr.
    logging.basicConfig(level=logging.INFO, stream=sys.stderr, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        server = build_server(load_config())
    except ConfigError as exc:
        print(f"Web Agent MCP cannot start: {exc}", file=sys.stderr)
        raise SystemExit(2) from exc
    server.run()        # stdio


__all__ = ["ExecutionState", "build_server", "main"]
