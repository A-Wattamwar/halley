"""The files a run leaves behind while it runs, kept one per process.

A replay
--------

The CLI gives the agent two paths: HALLEY_SERVED_JSON for the calls the replay served and
HALLEY_COST_JSON for its cost. Every Python process the agent starts inherits them and loads
the shim, so a single file at either path would hold only what the last process to exit wrote.

Each process writes a file of its own instead, in the directory `<path>.d/`:

- under HALLEY_SERVED_JSON, the calls it served, appended one JSON line at a time as each call
  is served. They are on disk before the process exits, however it exits.
- under HALLEY_COST_JSON, the slug of the hybrid cassette it wrote, if it wrote one.

`load_served` reads the first directory back as one list, and `cost_summary` derives the cost
from that list.

A directory holds one run. Whoever starts a run removes it first; the CLI does.

A recording
-----------
A recording keeps its calls the same way, under a path its first process makes and names to
the processes it starts: each appends the calls it records to a file of its own, and
`load_recorded` reads them back as one list, in the order `load_served` gives. The first
process writes the fixture from that list when it exits, and removes the directory.

Stdlib only: the evaluator imports this module in environments that have no HTTP library.
"""

import heapq
import json
import os
import shutil
import time
import uuid
from pathlib import Path

# This process's file for each path, keyed by (pid, path).
_own: dict[tuple[int, str], Path] = {}


def _directory(path: str) -> Path:
    return Path(f"{path}.d")


def _own_file(path: str, extension: str) -> Path:
    """The file this process writes for `path`.

    Keyed by pid, so a forked child gets a file of its own, not its parent's.
    """
    key = (os.getpid(), path)
    if key not in _own:
        directory = _directory(path)
        directory.mkdir(parents=True, exist_ok=True)
        # The name starts with the time the file was made, so the files sort in the order
        # their processes loaded the shim: `load_served` reads calls that tie on start time in
        # that order. The token keeps a reused pid from reaching an earlier process's file.
        # setdefault, so threads that get here together settle on one file.
        name = f"{time.time_ns():020d}-{os.getpid()}-{uuid.uuid4().hex[:8]}{extension}"
        _own.setdefault(key, directory / name)
    return _own[key]


# ── Served entries ────────────────────────────────────────────────────────

def mark_active(path: str) -> None:
    """Create this process's served file.

    An empty file tells `load_served` that a shim loaded and served nothing, which is not
    the same failure as no shim loading at all.
    """
    _own_file(path, ".jsonl").touch()


def append_served(path: str, entry: dict) -> None:
    """Add one served call to this process's file."""
    with open(_own_file(path, ".jsonl"), "a") as f:
        f.write(json.dumps(entry) + "\n")


def _read_served(file: Path) -> list[dict]:
    # A process killed in the middle of a write leaves a last line with no newline. It is
    # dropped; every complete line must parse.
    lines = file.read_text().split("\n")[:-1]
    return [json.loads(line) for line in lines]


def load_served(path: str) -> list[dict] | None:
    """The calls every process served, as one list. None when no shim loaded.

    The entries of one process keep their order. Processes are interleaved by the time each
    call started. Calls that started in the same millisecond come in the order their processes
    loaded the shim, which is the order of the file names.
    """
    files = sorted(_directory(path).glob("*.jsonl"))
    if not files:
        return None
    per_process = [_read_served(file) for file in files]
    return list(heapq.merge(*per_process, key=lambda entry: entry.get("started_at_ms", 0)))


# ── Recorded calls ────────────────────────────────────────────────────────

def start_recording(path: str) -> None:
    """Make the directory the processes of one recording write their calls to."""
    _directory(path).mkdir(parents=True)


def append_recorded(path: str, call: dict) -> None:
    """Add one recorded call to this process's file.

    Raises FileNotFoundError when the recording's directory is gone: the fixture has been
    written, and the directory is not made again for a call that cannot be in it.
    """
    if not _directory(path).is_dir():
        raise FileNotFoundError(f"the recording's directory, {_directory(path)}, is gone")
    append_served(path, call)


def load_recorded(path: str) -> list[dict]:
    """The calls every process recorded, as one list, in the order `load_served` gives."""
    return load_served(path) or []


def end_recording(path: str) -> None:
    """Remove the recording's directory, with the calls in it."""
    shutil.rmtree(_directory(path), ignore_errors=True)


# ── Cost ──────────────────────────────────────────────────────────────────

def note_cassette(path: str, slug: str) -> None:
    """Note the hybrid cassette this process wrote."""
    _own_file(path, ".json").write_text(json.dumps({"hybrid_cassette_slug": slug}))


def cost_summary(served: list[dict], path: str) -> dict:
    """What the run cost, from the served entries of every process.

    `hybrid_cassette_slug` names the cassettes noted under `path`. Each process that made a
    live call writes a cassette of its own, so there can be more than one.
    """
    live = [entry for entry in served if entry.get("source") == "live"]
    summary = {
        "hits": sum(1 for entry in served if entry.get("source") == "cassette"),
        "live_calls": len(live),
        "total_cost_usd": sum(entry.get("cost_usd", 0.0) for entry in live),
    }
    slugs = []
    for file in sorted(_directory(path).glob("*.json")):
        # A process killed while it wrote its note leaves one that does not parse. The cassette
        # it names is then not known, and the counts above do not depend on it.
        try:
            slugs.append(json.loads(file.read_text())["hybrid_cassette_slug"])
        except (ValueError, KeyError, TypeError):
            continue
    if slugs:
        summary["hybrid_cassette_slug"] = ", ".join(slugs)
    return summary
