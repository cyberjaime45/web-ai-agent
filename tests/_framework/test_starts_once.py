"""One start, one run: a start that comes again, one that is asked about before it arrives, and one that two servers
are given at once (``mcp_server.starts``). Nothing is run here: what would be is counted."""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

import pytest

pytest.importorskip("mcp", reason="the Web Agent MCP needs the `mcp` extra (uv sync --extra mcp)")

from mcp_server.executions import ExecutionManager
from mcp_server.models import ExecutionState
from mcp_server.server import _metadata, build_server
from mcp_server.starts import STARTS, Start, StartRefused, Starts
from tests._framework.test_mcp_adapter import _config, _flow

ID, OTHER = "d-00000000000000aa", "d-00000000000000bb"


@pytest.fixture(autouse=True)
def runs(monkeypatch) -> list[str]:
    """The executions that were set going."""
    going: list[str] = []

    async def run(self, execution):
        going.append(execution.execution_id)
    monkeypatch.setattr(ExecutionManager, "_run", run)
    return going


def start(manager: ExecutionManager, dispatch_id: str | None = ID, **changes):
    asked = {"flow_id": "app/login.md", "flow_path": manager._config.flows_dir / "app/login.md", "environment": "staging",
             "hosts": [], "profile": None, "label": "x", "inputs": {"APP_URL": "https://staging.example.com"},
             "metadata": {"task_id": "qa-1", **({"dispatch_id": dispatch_id} if dispatch_id else {})}}
    return manager.start(**{**asked, **changes})


def folders(root: Path) -> list[str]:
    return sorted(p.name for p in (root / "executions").iterdir() if p.name.startswith("web-"))


async def settled() -> None:
    for _ in range(3):
        await asyncio.sleep(0)


async def scenario_again(root: Path, runs: list[str]) -> None:
    first = ExecutionManager(_config(root))
    made = start(first, secrets={"APP_PASSWORD": "one"})
    assert start(first, secrets={"APP_PASSWORD": "one"}).execution_id == made.execution_id
    later = ExecutionManager(_config(root))                          # another server over the same folder
    assert start(later, secrets={"APP_PASSWORD": "two"}).execution_id == made.execution_id   # a secret is not compared
    found, execution = later.find(ID)
    assert execution.execution_id == found.execution_id == made.execution_id
    other, plain, plain_too = start(first, OTHER), start(first, None), start(first, None)
    await settled()
    assert runs == [made.execution_id, other.execution_id, plain.execution_id, plain_too.execution_id]
    assert len(set(runs)) == 4 and folders(root) == sorted(runs)
    kept = "".join(p.read_text() for p in (root / "executions" / STARTS).iterdir())
    assert "APP_PASSWORD" not in kept and "example.com" not in kept      # what was asked for is kept as a digest only


def test_the_same_start_sent_again_answers_with_its_run(tmp_path: Path, runs):
    asyncio.run(scenario_again(tmp_path, runs))


@pytest.mark.parametrize("changes", [{"flow_id": "app/other.md"}, {"environment": "qa5"}, {"inputs": {"APP_URL": "x"}},
                                     {"profile": "mobile"}, {"secrets": {"APP_PASSWORD": "x"}}, {"withheld": ["A"]},
                                     {"flow_path": None, "flow_text": "# Another page"}])
def test_the_id_of_one_start_is_refused_for_another_run(tmp_path: Path, runs, changes):
    async def scenario():
        manager = ExecutionManager(_config(tmp_path))
        made = start(manager)
        with pytest.raises(StartRefused, match=made.execution_id):
            start(manager, **changes)
        await settled()
        assert runs == [made.execution_id] == folders(tmp_path)
    asyncio.run(scenario())


def test_a_start_that_never_arrived_is_refused_once_that_was_said(tmp_path: Path, runs):
    async def scenario():
        asked, late = ExecutionManager(_config(tmp_path)), ExecutionManager(_config(tmp_path))
        for _ in range(2):
            closed, execution = asked.find(ID)
            assert closed.execution_id is None and execution is None
        with pytest.raises(StartRefused, match="came too late"):
            start(late)
        await settled()
        assert not runs and not folders(tmp_path)
    asyncio.run(scenario())


def test_a_start_that_arrives_while_its_id_is_being_closed_is_found(tmp_path: Path, runs):
    """The look found nothing, and the start came right after it: it is never said not to have arrived."""
    async def scenario():
        asked, starting = ExecutionManager(_config(tmp_path)), ExecutionManager(_config(tmp_path))
        look = asked._started

        def started(dispatch_id: str):
            found = look(dispatch_id)
            start(starting)
            return found
        asked._started = started
        said, execution = asked.find(ID)
        await settled()
        assert [said.execution_id] == [execution.execution_id] == runs
    asyncio.run(scenario())


def test_an_id_closed_while_its_run_is_being_written_down_runs_nothing(tmp_path: Path, runs, monkeypatch):
    """The start passed the first look, and the id was closed before it was taken."""
    async def scenario():
        manager, asked = ExecutionManager(_config(tmp_path)), ExecutionManager(_config(tmp_path))
        save = ExecutionManager._save

        def save_then_closed(self, execution):
            assert asked._starts.claim(Start(ID, None)) is None
            save(self, execution)
        monkeypatch.setattr(ExecutionManager, "_save", save_then_closed)
        with pytest.raises(StartRefused, match="came too late"):
            start(manager)
        await settled()
        assert not runs and not folders(tmp_path)                    # nothing is left to be taken for a run
    asyncio.run(scenario())


def test_of_many_servers_given_one_start_one_takes_it(tmp_path: Path):
    waiting, taken = threading.Barrier(8), []

    def take(number: int) -> None:
        starts = Starts(tmp_path)
        waiting.wait()
        taken.append((number, starts.claim(Start(ID, f"web-{number}"))))
    threads = [threading.Thread(target=take, args=(n,)) for n in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    [winner] = [number for number, before in taken if before is None]
    assert {before.execution_id for _, before in taken if before is not None} == {f"web-{winner}"}
    assert [p.suffix for p in (tmp_path / STARTS).iterdir()] == [".json"]          # whole, and nothing left over


def test_a_start_that_cannot_be_put_on_record_runs_nothing(tmp_path: Path, runs, monkeypatch):
    async def scenario():
        manager = ExecutionManager(_config(tmp_path))

        def refuse(*_):
            raise OSError("no space left")
        monkeypatch.setattr("mcp_server.starts.os.link", refuse)
        with pytest.raises(OSError, match="no space left"):
            start(manager)
        await settled()
        assert not runs and not folders(tmp_path)
    asyncio.run(scenario())


def test_a_run_started_before_starts_were_kept_is_found_by_its_label(tmp_path: Path, runs):
    async def scenario():
        before = ExecutionManager(_config(tmp_path))
        made = start(before)
        await settled()
        for kept in (tmp_path / "executions" / STARTS).iterdir():                  # as version 1.6.0 left it
            kept.unlink()
        now = ExecutionManager(_config(tmp_path))
        assert now.find(ID)[1].execution_id == made.execution_id
        assert start(now).execution_id == made.execution_id
        with pytest.raises(StartRefused):
            start(now, environment="qa5")
        assert runs == [made.execution_id]
    asyncio.run(scenario())


def test_the_records_of_earlier_runs_are_read_once_and_not_for_every_start(tmp_path: Path, runs, monkeypatch):
    async def scenario():
        before = ExecutionManager(_config(tmp_path))
        old = [start(before, f"d-00000000000000{n:02}") for n in range(5)]
        await settled()
        for kept in (tmp_path / "executions" / STARTS).iterdir():
            kept.unlink()
        read, plain = [], ExecutionManager._read
        monkeypatch.setattr(ExecutionManager, "_read", staticmethod(lambda folder: read.append(folder.name) or plain(folder)))
        now = ExecutionManager(_config(tmp_path))
        assert now.find(ID)[1] is None
        assert sorted(read) == sorted(e.execution_id for e in old)
        del read[:]
        late = start(before, OTHER)                                  # another server's, since
        for kept in (tmp_path / "executions" / STARTS).iterdir():
            kept.unlink()
        assert now.find(OTHER)[0].execution_id == late.execution_id and read.count(old[0].execution_id) == 0
        assert now.find("d-0000000000000003")[1].execution_id == old[3].execution_id
        assert now.find("d-00000000000000cc")[1] is None and read.count(late.execution_id) <= 2
    asyncio.run(scenario())


async def ask(server, tool: str, **arguments) -> dict:
    return (await server.call_tool(tool, arguments))[1]


def test_the_lookup_says_never_started_only_where_that_is_known(tmp_path: Path, runs, monkeypatch):
    """Three answers that are not a run: it never arrived, its record is gone, and it cannot be told. Only the first says
    that nothing was started."""
    _flow(tmp_path, "app/login.md", '# Login\n\n## Page\n- goto: "https://staging.example.com/"\n')
    (tmp_path / "environments.toml").write_text('[environments.staging]\nhosts = ["staging.example.com"]\n')

    async def scenario():
        server = build_server(_config(tmp_path))
        labels = {f"label{i:02}": "x" for i in range(30)} | {"dispatch_id": ID}      # past the limit, and kept all the same
        made = await ask(server, "run_flow", flow="app/login.md", environment="staging", metadata=labels)
        assert made["error"] is None, made
        again = await ask(server, "run_flow", flow="app/login.md", environment="staging", metadata=labels)
        found = await ask(server, "find_execution", dispatch_id=ID)
        assert again["execution_id"] == found["execution_id"] == made["execution_id"] and found["error"] is None
        assert found["status"] == ExecutionState.QUEUED

        long = "d" * 600                                             # longer than a label is kept
        kept = await ask(server, "run_flow", flow="app/login.md", environment="staging", metadata={"dispatch_id": long})
        assert (await ask(server, "find_execution", dispatch_id=long))["execution_id"] == kept["execution_id"]

        never = await ask(server, "find_execution", dispatch_id=OTHER)
        assert never["error"]["code"] == "EXECUTION_NOT_FOUND" and never["error"]["details"]["started"] is False
        late = await ask(server, "run_flow", flow="app/login.md", environment="staging", metadata={"dispatch_id": OTHER})
        explored = await ask(server, "explore_page", url="https://staging.example.com/", environment="staging",
                             metadata={"dispatch_id": OTHER})
        assert late["error"]["code"] == explored["error"]["code"] == "INVALID_REQUEST"
        assert "came too late" in late["error"]["message"] and "came too late" in explored["error"]["message"]
        assert (await ask(server, "find_execution", dispatch_id=""))["error"]["code"] == "INVALID_REQUEST"

        [marker] = [p for p in (tmp_path / "executions" / STARTS).iterdir() if made["execution_id"] in p.read_text()]
        record = tmp_path / "executions" / made["execution_id"] / "execution.json"
        record.unlink()
        elsewhere = build_server(_config(tmp_path))
        gone = await ask(elsewhere, "find_execution", dispatch_id=ID)
        assert gone["error"]["code"] == "EXECUTION_NOT_FOUND" and "started" not in gone["error"]["details"]
        marker.write_text("{")
        unclear = await ask(elsewhere, "find_execution", dispatch_id=ID)
        assert unclear["error"]["code"] == "WEB_AGENT_ERROR" and "started" not in unclear["error"]["details"]
        await settled()
        assert runs == [made["execution_id"], kept["execution_id"]]
    asyncio.run(scenario())


def test_the_labels_kept_always_name_the_start():
    labels = _metadata({f"label{i:02}": "x" for i in range(30)} | {"dispatch_id": ID})
    assert len(labels) == 20 and labels["dispatch_id"] == ID and json.dumps(labels)
