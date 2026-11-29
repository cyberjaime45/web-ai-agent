"""The model a client hands a run (`llm` on run_flow and explore_page): it replaces the Web Agent's own model
configuration for that run only, is kept nowhere, and its key is masked in what the run printed. Without a
server, a real subprocess or a browser."""

from __future__ import annotations

import asyncio
import json
import tomllib
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="the Web Agent MCP needs the `mcp` extra (uv sync --extra mcp)")

from mcp_server import authoring, results
from mcp_server.executions import ExecutionManager
from mcp_server.server import _bad_llm
from tests._framework.test_mcp_adapter import _config

KEY = "sk-handed-to-this-run-0123456789"
HANDED = {"provider": "anthropic", "model": "claude-handed", "effort": "high", "api_key": KEY}
OWN = {"AI_PROVIDER": "openai", "LLM_MODEL": "own-model", "LLM_KEY": "sk-the-agents-own-key"}


@pytest.fixture(autouse=True)
def _own_model(monkeypatch):
    """The Web Agent's own model configuration, as its environment or .env would give it; no key remembered."""
    for name, value in OWN.items():
        monkeypatch.setenv(name, value)
    for name in ("WEB_AGENT_MCP_LLM", "JANUS_LLM"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(results, "_HANDED_KEYS", set())


def _spawned(root: Path, monkeypatch, llm: dict[str, str] | None) -> tuple[dict[str, str], ExecutionManager, str]:
    """The environment the run of one execution is started with, the manager, and the execution's id."""
    seen: dict[str, str] = {}

    async def no_run(self, execution):          # the run itself is not what is tested here
        return None

    async def subprocess(*command, env, **kwargs):
        seen.update(env)
        return object()

    monkeypatch.setattr(ExecutionManager, "_run", no_run)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", subprocess)
    (root / "flows").mkdir(exist_ok=True)
    flow = root / "flows" / "one.md"
    flow.write_text('# One\n\n## Steps\n- goto: "https://staging.example.com/"\n', encoding="utf-8")

    async def scenario() -> tuple[ExecutionManager, str]:
        manager = ExecutionManager(_config(root))
        execution = manager.start(flow_id="one.md", flow_path=flow, environment="staging", hosts=[], profile=None,
                                  label="One", metadata={}, llm=llm)
        await asyncio.sleep(0)
        await manager._spawn(execution)
        return manager, execution.execution_id

    manager, execution_id = asyncio.run(scenario())
    return seen, manager, execution_id


def test_a_handed_model_replaces_the_agents_own_for_that_run(tmp_path: Path, monkeypatch):
    env, manager, execution_id = _spawned(tmp_path, monkeypatch, HANDED)
    assert (env["AI_PROVIDER"], env["LLM_MODEL"], env["LLM_KEY"]) == ("anthropic", "claude-handed", KEY)
    record = (tmp_path / "executions" / execution_id / "execution.json").read_text()
    assert KEY not in record and len(json.loads(record)["model_key_sha256"]) == 64     # a digest, never the key
    assert not manager._llm                                                      # handed over once, kept nowhere


def test_an_empty_provider_runs_without_a_model_whatever_the_agent_has(tmp_path: Path, monkeypatch):
    env, _, _ = _spawned(tmp_path, monkeypatch, {"provider": ""})
    assert (env["AI_PROVIDER"], env["LLM_KEY"]) == ("", "")      # set to nothing: not filled from .env either


def test_a_run_handed_nothing_uses_the_agents_own_configuration(tmp_path: Path, monkeypatch):
    env, manager, execution_id = _spawned(tmp_path, monkeypatch, None)
    assert {name: env[name] for name in OWN} == OWN
    assert not manager.get(execution_id).model_key_sha256
    monkeypatch.setenv("WEB_AGENT_MCP_LLM", "off")              # a client without an LLM, said at the start
    env, _, _ = _spawned(tmp_path, monkeypatch, None)
    assert (env["AI_PROVIDER"], env["LLM_KEY"]) == ("", "")
    env, _, _ = _spawned(tmp_path, monkeypatch, HANDED)         # what a run is handed is the later word
    assert env["AI_PROVIDER"] == "anthropic"


def test_a_handed_key_is_masked_in_the_log_and_withheld_once_it_cannot_be(tmp_path: Path, monkeypatch):
    _, manager, execution_id = _spawned(tmp_path, monkeypatch, HANDED)
    values = results.credential_values(tmp_path)
    assert results.masked(f"401 for key {KEY}", values) == "401 for key ******"
    execution = manager.get(execution_id)
    assert not manager.output_withheld(execution)               # this server can mask it: the log is given
    monkeypatch.setattr(results, "_HANDED_KEYS", set())         # another server process: the key is not known
    restarted = ExecutionManager(_config(tmp_path))
    again = restarted._read(tmp_path / "executions" / execution_id)
    assert again.model_key_sha256 and restarted.output_withheld(again)
    # the client hands the same key with its next run: the earlier run's log can be masked again, and is given
    results.remember_handed(KEY)
    assert not restarted.output_withheld(again)
    monkeypatch.setattr(results, "_HANDED_KEYS", {"sk-another-key-entirely"})   # another key is no reason to
    assert restarted.output_withheld(again)


@pytest.mark.parametrize(("llm", "problem"), [
    (None, None),
    ({"provider": ""}, None),
    (HANDED, None),
    ({**HANDED, "provider": "local"}, "no client for provider 'local'"),
    ({**HANDED, "model": " "}, "model must be"),
    ({**HANDED, "api_key": ""}, "api_key must be"),
    ({**HANDED, "api_key": "two\nlines"}, "api_key must be"),
    ({**HANDED, "temperature": "1"}, "unknown field 'temperature'"),
    ({"provider": 3}, "an object of text values"),
])
def test_what_is_handed_is_checked_before_a_run_is_made(llm, problem):
    said = _bad_llm(llm)
    assert (said is None) if problem is None else (problem in said)
    assert KEY not in (said or "")                              # an error never repeats the key


def test_an_exploration_follows_what_it_is_handed(monkeypatch):
    assert '"max_ai_calls=0"' in authoring.explore_markdown("https://a/", 1, 4, no_ai=True)
    monkeypatch.setenv("WEB_AGENT_MCP_LLM", "off")
    assert "max_ai_calls" not in authoring.explore_markdown("https://a/", 1, 4, no_ai=False)    # a model was handed
    assert '"max_ai_calls=0"' in authoring.explore_markdown("https://a/", 1, 4)                # nothing said


def test_the_manifest_says_which_providers_the_agent_can_be_handed():
    from app.layers.providers import PROVIDERS
    manifest = tomllib.loads((Path(__file__).resolve().parents[2] / "janus-extension.toml").read_text())
    assert manifest["llm"]["use"] == "optional" and sorted(manifest["llm"]["providers"]) == sorted(PROVIDERS)


def test_the_runs_model_key_is_never_a_value_a_flow_can_use(monkeypatch):
    """Whoever's key it is: a step that names it fails before anything is typed or opened."""
    from app.flow.placeholders import PlaceholderError, resolve_env_placeholders
    from app.schemas.actions import ActionType, FlowAction
    monkeypatch.setenv("LLM_KEY", KEY)
    monkeypatch.setenv("APP_URL", "https://staging.example.com")
    for args in (["#q", "{LLM_KEY}"], ["#q", "<LLM_KEY>"], ["{APP_URL}/?k={LLM_KEY}"]):
        step = FlowAction(type=ActionType.FILL, args=args, raw=f"- fill: {args}", step_num=1, section="S")
        with pytest.raises(PlaceholderError, match="the model key of the run") as refused:
            resolve_env_placeholders(step)
        assert KEY not in str(refused.value)
    plain = FlowAction(type=ActionType.GOTO, args=["{APP_URL}/x"], raw='- goto: "{APP_URL}/x"', step_num=1, section="S")
    assert resolve_env_placeholders(plain).args == ["https://staging.example.com/x"]


def test_what_is_kept_of_a_handed_model_is_only_what_the_run_needs():
    from mcp_server.server import _clean_llm
    assert _clean_llm(None) is None
    assert _clean_llm({"provider": "", "api_key": KEY}) == {"provider": ""}       # "no model": the key goes nowhere
    assert _clean_llm({**HANDED, "api_key": f"  {KEY} ", "base_url": "http://x"}) == {
        "provider": "anthropic", "model": "claude-handed", "api_key": KEY}
    assert "effort must be" in _bad_llm({**HANDED, "effort": "x" * 600})


def test_a_handed_key_is_masked_in_a_result_as_well():
    results.remember_handed(KEY)
    result = {"failures": [{"message": f"401 invalid key {KEY}", "evidence": {"trace": None}}], "healed_steps": 2}
    assert results.without_handed(result) == {
        "failures": [{"message": "401 invalid key ******", "evidence": {"trace": None}}], "healed_steps": 2}
