"""One start, one run: the ids clients give their starts (``metadata.dispatch_id``) and the run each one made.

A client that lost the answer to run_flow finds the run by the id it sent (find_execution), and the same start
sent again answers with that run instead of making another. One file per id, ``<executions_dir>/.starts/<digest
of the id>.json``, made whole or not at all: of two servers given the same start, one gets to run it.

An id that is asked about before its start arrived is closed (its file names no run): that start is then refused
if it still comes, so "it never arrived" stays true once it was said.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from mcp_server import results

STARTS = ".starts"              # under the executions folder: one file per start


class StartRefused(Exception):
    """A start that makes no run: its id was closed, or used for another one."""


@dataclass(frozen=True)
class Start:
    dispatch_id: str
    execution_id: str | None    # None: closed, it was asked about before it arrived
    asked: str = ""             # a digest of what it asked for ("": not known)
    at: float = field(default_factory=time.time)


def digest(*asked: Any) -> str:
    """What a start asked for, to tell the same start from another under its id."""
    return hashlib.sha256(json.dumps(asked, sort_keys=True, default=str).encode()).hexdigest()


class Starts:
    def __init__(self, executions_dir: Path) -> None:
        self._folder = executions_dir / STARTS

    def get(self, dispatch_id: str) -> Start | None:
        """The start on record under *dispatch_id*. A file that is there and cannot be read is an OSError: what it
        says is not known, which is not the same as no start."""
        path = self._path(dispatch_id)
        if not path.exists():
            return None
        record = results.read_json(path)
        try:
            start = Start(**record)
        except TypeError as exc:
            raise OSError(f"the record of the start {dispatch_id} cannot be read ({path})") from exc
        if start.dispatch_id != dispatch_id or not (start.execution_id is None or isinstance(start.execution_id, str)):
            raise OSError(f"the record of the start {dispatch_id} says something else ({path})")
        return start

    def claim(self, start: Start) -> Start | None:
        """*start* put on record; or the one that is there under its id already, and nothing is written."""
        self._folder.mkdir(parents=True, exist_ok=True)
        path = self._path(start.dispatch_id)
        whole = self._folder / f"{uuid.uuid4().hex}.tmp"
        try:
            whole.write_text(json.dumps(asdict(start)), encoding="utf-8")
            os.link(whole, path)                # fails when the file is there: nobody's start is written over
            return None
        except FileExistsError:
            return self.get(start.dispatch_id)
        finally:
            with contextlib.suppress(OSError):
                whole.unlink()

    def _path(self, dispatch_id: str) -> Path:
        return self._folder / f"{hashlib.sha256(dispatch_id.encode()).hexdigest()}.json"
