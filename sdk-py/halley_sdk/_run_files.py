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
`load_recorded` reads them back as one list, in the order `load_served` gives. Each process
also leaves a member file while it runs. When a process leaves, by `leave_recording`, it writes
the fixture from the calls of all of them, under a lock, so the last to leave writes every call.
The directory is removed when no other member is still running.

Stdlib only: the evaluator imports this module in environments that have no HTTP library.
"""

import contextlib
import heapq
import json
import os
import shutil
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

try:
    import fcntl
except ImportError:  # not POSIX: the processes of a recording do not wait for each other
    fcntl = None

# This process's file for each path, keyed by (pid, path).
_own: dict[tuple[int, str], Path] = {}


def _directory(path: str) -> Path:
    return Path(f"{path}.d")


def _own_file(path: str, extension: str, make: bool = True) -> Path:
    """The file this process writes for `path`, in a directory made if `make`.

    Keyed by pid, so a forked child gets a file of its own, not its parent's.
    """
    key = (os.getpid(), path)
    if key not in _own:
        directory = _directory(path)
        if make:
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
#
# The directory also holds `recording.json`, what `start_recording` was given, a `.lock` taken
# by a process that joins or leaves, and one `<pid>.member` file for each process of the
# recording. A member holds an exclusive lock on its file for as long as it can still write.
# The system drops it when the process exits, however it exits, and when it replaces itself
# with `exec`: the file is not inherited. A forked child shares its parent's lock.

_ABOUT = "recording.json"
_member_fd: dict[str, int] = {}  # this process's member lock, by path


def start_recording(path: str, about: dict) -> None:
    """Make the directory the processes of one recording write their calls to.

    `about` is what each of them needs to write the recording's fixture the same way.
    """
    directory = _directory(path)
    directory.mkdir(parents=True)
    (directory / _ABOUT).write_text(json.dumps(about))


def about_recording(path: str) -> dict | None:
    """What `start_recording` was given. None when the recording has ended."""
    try:
        return json.loads((_directory(path) / _ABOUT).read_text())
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _locked(path: str) -> Iterator[None]:
    """Hold the recording's lock. FileNotFoundError when the recording has ended."""
    held = os.open(_directory(path) / ".lock", os.O_WRONLY | os.O_CREAT, 0o600)
    try:
        if fcntl:
            fcntl.flock(held, fcntl.LOCK_EX)
        yield
    finally:
        os.close(held)


def _member(path: str, pid: int) -> Path:
    return _directory(path) / f"{pid}.member"


def join_recording(path: str) -> bool:
    """Make this process a member of the recording. False when the recording has ended.

    A forked child does not join: it shares its parent's lock, which the system holds until
    both have let go of it.
    """
    try:
        with _locked(path):
            held = os.open(_member(path, os.getpid()), os.O_WRONLY | os.O_CREAT, 0o600)
            if fcntl:
                fcntl.flock(held, fcntl.LOCK_EX)
            _member_fd[path] = held
    except FileNotFoundError:
        return False
    return True


def _forget_memberships() -> None:
    """Let go of every recording this process is a member of, as if it had exited. For tests."""
    for held in _member_fd.values():
        os.close(held)
    _member_fd.clear()


def append_recorded(path: str, call: dict) -> None:
    """Add one recorded call to this process's file.

    Raises FileNotFoundError when the recording's directory is gone: its fixture has been
    written, and the directory is not made again for a call that cannot be in it.
    """
    with open(_own_file(path, ".jsonl", make=False), "a") as f:
        f.write(json.dumps(call) + "\n")


def load_recorded(path: str) -> list[dict]:
    """The calls every process recorded, as one list, in the order `load_served` gives."""
    return load_served(path) or []


def _still_member(member: Path) -> bool:
    """Whether the process of `member` holds its lock, so can still write."""
    if not fcntl:
        return True  # nothing tells: the directory is left rather than removed early
    try:
        held = os.open(member, os.O_WRONLY)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(held)
    return False


def leave_recording(path: str, write: Callable[[list[dict]], None]) -> tuple[int, bool]:
    """This process leaves the recording. `(calls, ended)`: how many calls the recording holds,
    and whether this process ended it.

    `write` is given every call kept so far, so the fixture holds every call even when the last
    member leaves without its exit handlers. Under the lock, so that two processes leaving at
    once do not write at once, and the one that writes last has read last.

    The last member removes the directory, once `write` has returned: if `write` raises, the
    calls stay. (0, False) when the recording had ended already.
    """
    try:
        with _locked(path):
            held = _member_fd.pop(path, None)
            if held is not None:
                os.close(held)
            # Still held after this process has let go: a forked child shares it, and is a member.
            mine = _member(path, os.getpid())
            if not _still_member(mine):
                mine.unlink(missing_ok=True)
            others = [m for m in _directory(path).glob("*.member") if _still_member(m)]
            calls = load_recorded(path)
            if calls:
                write(calls)
            if others:
                return len(calls), False
            shutil.rmtree(_directory(path), ignore_errors=True)
            return len(calls), True
    except FileNotFoundError:
        if about_recording(path) is not None:
            raise  # from `write`, not from a recording that has ended
        return 0, False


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
