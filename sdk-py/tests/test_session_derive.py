"""Deriving a cassette's events file from the files it keeps.

The harness here is made up. Its session is a directory with `log.jsonl`, each line of which
is an ATIF event written by hand, and its adapter is in this file. No harness is named and no
recorded session is read.
"""

import io
import json
import os
import stat

import pytest

atif = pytest.importorskip("atif", reason="a session cassette is derived with the atif package, which needs Python 3.12")
pytest.importorskip("pydantic", reason="atif validates with pydantic")

from atif.adapters import ConvertResult
from atif.findings import Finding, Severity

from halley_sdk.session import cassette
from halley_sdk.session import derive as derive_module
from halley_sdk.session.cassette import Cassette
from halley_sdk.session.derive import EVENTS, Derived, DeriveError, derive

ROOT = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"
# Two more sessions of the cassette: one whose id sorts before the root's, one after.
BEFORE = "0a1b2c3d-4e5f-4a6b-8c7d-9e0f1a2b3c4d"
AFTER = "5e1d0c9b-7a6f-4e3d-8c2b-1a0f9e8d7c6b"

OPENING = {"type": "meta", "meta": {"schema_version": "ATIF-v2.0", "document_type": "events"}}


def _event(event_id: str, second: int, source: str, text: str) -> bytes:
    """A line of the made-up harness's log: a step, as ATIF has it in an event."""
    event = {
        "event_id": event_id,
        "timestamp": f"2026-01-05T10:00:{second:02d}.000Z",
        "step": {"source": source, "content": [{"type": "text", "text": text}]},
    }
    return json.dumps(event).encode() + b"\n"


PROMPT = _event("prompt-1", 1, "user", "hello")
REPLY = _event("reply-1", 2, "agent", "hello to you")
PROMPT_2 = _event("prompt-2", 3, "user", "and then")


def _records(session_id: str, log: bytes) -> list:
    """The records the made-up adapter writes for a session with this log."""
    opened = {
        "event_id": f"{session_id}:opened",
        "timestamp": "2026-01-05T10:00:00.000Z",
        "trajectory": {"agent": {"name": "made-up"}},
    }
    events = [opened] + [json.loads(line) for line in log.splitlines()]
    return [OPENING] + [
        {"type": "event", "session_id": session_id, "trajectory_id": session_id, "event": event} for event in events
    ]


def _lines(records: list) -> list:
    """The lines `atif` writes for these records."""
    written = io.BytesIO()
    atif.write_raw_records(records, written)
    return written.getvalue().splitlines(keepends=True)


class MadeUp:
    """The adapter of the made-up harness. It keeps what it was called with."""

    format = "made-up"

    def __init__(self, findings=()):
        self.findings = tuple(findings)
        self.calls = []

    def import_path(self, source, destination, *, options=None):
        files = {str(path.relative_to(source)): path.read_bytes() for path in source.rglob("*") if path.is_file()}
        self.calls.append((source, files, options))
        atif.write_raw_records(_records(options.session_id, files["log.jsonl"]), destination)
        return ConvertResult(records_written=1, findings=self.findings)


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def _entries(directory) -> list:
    return sorted(path.name for path in directory.iterdir())


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A home of the test's own, and an environment that names no directory and no repository."""
    assert not any((path / ".git").exists() for path in (tmp_path, *tmp_path.parents)), (
        f"these tests need a temporary directory outside any git work tree, and {tmp_path} is in one"
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("HALLEY_SESSIONS_DIR", raising=False)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    monkeypatch.setattr(cassette, "_PAUSE", 0)
    return home


@pytest.fixture
def held(tmp_path):
    return Cassette(tmp_path / "sessions", ROOT)


@pytest.fixture
def record(tmp_path, held):
    """Bring a session's log into the cassette as it now is, as `record` will."""
    harness = tmp_path / "harness"
    harness.mkdir()

    def record(log: bytes, session_id: str = ROOT) -> None:
        (harness / session_id).write_bytes(log)
        with held.writing() as writer:
            writer.add_growing(session_id, "log.jsonl", harness / session_id)

    return record


def _derive(held, adapter=None, **more) -> Derived:
    with held.writing() as writer:
        return derive(writer, adapter or MadeUp(), **more)


# ── The events file ───────────────────────────────────────────────────────


def test_the_events_file_holds_what_the_adapter_made_of_the_session_line_for_line(held, record):
    record(PROMPT + REPLY)
    derived = _derive(held)
    assert derived.events == held.directory / "session.atif-e.jsonl" == held.directory / EVENTS
    assert derived.events.read_bytes() == b"".join(_lines(_records(ROOT, PROMPT + REPLY)))
    assert atif.validate(derived.events) == []


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_the_events_file_is_private_whatever_the_umask(held, record, umask, mask):
    record(PROMPT)
    umask(mask)
    assert _mode(_derive(held).events) == 0o600


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_the_file_the_adapter_wrote_is_private_once_it_has_returned_whatever_the_umask(held, record, umask, mask, monkeypatch):
    record(PROMPT)
    seen = []
    copy = derive_module._copy_records

    def looking(converted, *rest, **more):
        seen.append((_mode(converted), _mode(converted.parent)))
        return copy(converted, *rest, **more)

    monkeypatch.setattr(derive_module, "_copy_records", looking)
    umask(mask)
    _derive(held)
    assert seen == [(0o600, 0o700)]


@pytest.fixture
def umask():
    """Set the umask for one test, and put the old one back after it."""
    old = os.umask(0o022)

    def set_umask(mask: int) -> None:
        os.umask(mask)

    yield set_umask
    os.umask(old)


def test_deriving_leaves_nothing_else_in_the_cassette(held, record):
    record(PROMPT)
    _derive(held)
    assert _entries(held.directory) == [".lock", "blobs", "raw", EVENTS]


def test_the_events_file_is_made_anew_from_everything_kept_each_time(held, record):
    record(PROMPT)
    _derive(held)
    record(PROMPT + REPLY + PROMPT_2)
    derived = _derive(held)
    assert derived.events.read_bytes() == b"".join(_lines(_records(ROOT, PROMPT + REPLY + PROMPT_2)))
    assert _entries(held.directory) == [".lock", "blobs", "raw", EVENTS]


def test_deriving_changes_nothing_that_is_kept(held, record):
    record(PROMPT + REPLY)
    kept = held.growing(ROOT, "log.jsonl")
    before = (kept.read_bytes(), os.stat(kept).st_mtime_ns)
    _derive(held)
    assert (kept.read_bytes(), os.stat(kept).st_mtime_ns) == before
    assert os.stat(kept).st_nlink == 1


# ── What the adapter is given ─────────────────────────────────────────────


def test_the_adapter_is_given_the_session_as_its_harness_keeps_it_and_the_session_s_id(held, record):
    record(PROMPT + REPLY)
    adapter = MadeUp()
    _derive(held, adapter)
    [(source, files, options)] = adapter.calls
    assert source.name == ROOT
    assert files == {"log.jsonl": PROMPT + REPLY}
    assert options.session_id == ROOT


def test_the_adapter_is_called_once_for_each_session_the_cassette_holds(held, record):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    adapter = MadeUp()
    _derive(held, adapter)
    assert [(source.name, files, options.session_id) for source, files, options in adapter.calls] == [
        (ROOT, {"log.jsonl": PROMPT}, ROOT),
        (AFTER, {"log.jsonl": PROMPT_2}, AFTER),
    ]


def test_what_the_adapter_reported_is_given_back(held, record):
    record(PROMPT)
    found = Finding("made-up-odd-line", Severity.ERROR, "a line the adapter could not map")
    assert _derive(held, MadeUp(findings=[found])).findings == (found,)
    assert _derive(held).findings == ()


# ── More than one session ─────────────────────────────────────────────────


def test_the_root_session_s_events_come_first_and_then_each_other_session_s_in_the_order_of_the_ids(held, record):
    record(PROMPT_2, session_id=AFTER)
    record(REPLY, session_id=BEFORE)
    record(PROMPT)
    assert BEFORE < ROOT < AFTER
    derived = _derive(held)
    root, before, after = (_lines(_records(session_id, log)) for session_id, log in ((ROOT, PROMPT), (BEFORE, REPLY), (AFTER, PROMPT_2)))
    # One opening line, the root's. The other sessions' events follow without theirs.
    assert derived.events.read_bytes() == b"".join(root + before[1:] + after[1:])
    assert atif.validate(derived.events) == []


def test_a_cassette_that_holds_no_root_session_is_derived_from_the_sessions_it_holds(held, record):
    record(PROMPT, session_id=AFTER)
    assert _derive(held).events.read_bytes() == b"".join(_lines(_records(AFTER, PROMPT)))


# ── When it cannot be made ────────────────────────────────────────────────


def test_a_cassette_that_holds_no_session_has_nothing_to_derive_from(held):
    with pytest.raises(DeriveError, match="holds no session's files"):
        _derive(held)
    assert _entries(held.directory) == [".lock", "blobs", "raw"]


class Failing(MadeUp):
    """An adapter that fails on one session, after it has written what it could."""

    def __init__(self, session_id, error):
        super().__init__()
        self.session_id, self.error = session_id, error

    def import_path(self, source, destination, *, options=None):
        result = super().import_path(source, destination, options=options)
        if options.session_id == self.session_id:
            raise self.error
        return result


class Writing(MadeUp):
    """An adapter that writes what it is told to, whatever the session holds. None is no file."""

    def __init__(self, written):
        super().__init__()
        self.written = written

    def import_path(self, source, destination, *, options=None):
        if self.written is not None:
            destination.write_bytes(self.written)
        return ConvertResult()


VIEW_OPENING = b'{"type":"meta","meta":{"schema_version":"ATIF-v2.0","document_type":"trajectories"}}\n'
A_RECORD = _lines(_records(ROOT, PROMPT))[1]

CANNOT = [
    (Failing(ROOT, ValueError("the log is not one of ours")), "could not turn session .* into events: the log is not one of ours"),
    (Failing(AFTER, OSError("no such file")), f"could not turn session {AFTER} into events"),
    (Writing(None), "wrote no events"),
    (Writing(b""), "does not open as an ATIF events file"),
    (Writing(A_RECORD), "does not open as an ATIF events file"),
    (Writing(VIEW_OPENING + A_RECORD), "does not open as an ATIF events file"),
    (Writing(b"[]\n" + A_RECORD), "does not open as an ATIF events file"),
    (Writing(b'{"type":"event","meta":{"document_type":"events"}}\n' + A_RECORD), "does not open as an ATIF events file"),
    (Writing(b'{"a":' * 200_000 + b"1" + b"}" * 200_000 + b"\n"), "does not open as an ATIF events file"),
    (Writing(_lines([OPENING])[0] + b"not json\n"), "a line that is not a record"),
    (Writing(_lines([OPENING])[0] + b"[1, 2]\n"), "a line that is not a record"),
    (Writing(_lines([OPENING])[0] + A_RECORD + A_RECORD[:20]), "a line that is not a record"),
    (Writing(_lines([OPENING])[0] + b'{"a":' * 200_000 + b"1" + b"}" * 200_000 + b"\n"), "a line that is not a record"),
]
CANNOT_IDS = [
    "the-adapter-fails",
    "the-adapter-fails-on-a-later-session",
    "no-file",
    "an-empty-file",
    "no-opening-line",
    "the-opening-line-of-a-view",
    "an-opening-line-that-is-not-a-record",
    "an-opening-line-of-another-type",
    "an-opening-line-nested-too-deep-to-read",
    "a-line-that-is-not-json",
    "a-line-that-is-not-an-object",
    "a-last-line-cut-short",
    "a-line-nested-too-deep-to-read",
]


@pytest.mark.parametrize("adapter, message", CANNOT, ids=CANNOT_IDS)
def test_when_the_events_cannot_be_made_the_last_file_stays_and_nothing_is_left(held, record, adapter, message):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    last = _derive(held).events.read_bytes()
    record(PROMPT + REPLY)
    with pytest.raises(DeriveError, match=message):
        _derive(held, adapter)
    assert (held.directory / EVENTS).read_bytes() == last
    assert _entries(held.directory) == [".lock", "blobs", "raw", EVENTS]


@pytest.mark.parametrize("adapter, message", CANNOT, ids=CANNOT_IDS)
def test_when_the_first_events_cannot_be_made_there_is_no_events_file(held, record, adapter, message):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    with pytest.raises(DeriveError, match=message):
        _derive(held, adapter)
    assert _entries(held.directory) == [".lock", "blobs", "raw"]


def test_a_failure_of_the_adapter_is_given_as_the_cause(held, record):
    record(PROMPT)
    error = ValueError("the log is not one of ours")
    with pytest.raises(DeriveError) as raised:
        _derive(held, Failing(ROOT, error))
    assert raised.value.__cause__ is error


def test_a_last_line_the_adapter_left_without_its_end_is_ended(held, record):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    whole = b"".join(_lines(_records(ROOT, PROMPT)))

    class Unended(MadeUp):
        def import_path(self, source, destination, *, options=None):
            result = super().import_path(source, destination, options=options)
            destination.write_bytes(destination.read_bytes().rstrip(b"\n"))
            return result

    derived = _derive(held, Unended())
    assert derived.events.read_bytes() == whole + b"".join(_lines(_records(AFTER, PROMPT_2))[1:])


def test_an_opening_line_the_adapter_left_without_its_end_is_ended(held, record):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    opening = _lines([OPENING])[0]

    class OnlyOpening(MadeUp):
        """An adapter that writes, for the root session, the opening line alone and without its end."""

        def import_path(self, source, destination, *, options=None):
            result = super().import_path(source, destination, options=options)
            if options.session_id == ROOT:
                destination.write_bytes(opening.rstrip(b"\n"))
            return result

    derived = _derive(held, OnlyOpening())
    assert derived.events.read_bytes() == opening + b"".join(_lines(_records(AFTER, PROMPT_2))[1:])


def test_an_interrupt_in_the_adapter_is_not_made_a_failure_to_derive(held, record):
    record(PROMPT)
    with pytest.raises(KeyboardInterrupt):
        _derive(held, Failing(ROOT, KeyboardInterrupt()))
    assert _entries(held.directory) == [".lock", "blobs", "raw"]


def test_a_blank_line_of_the_adapter_s_is_left_out(held, record):
    record(PROMPT)
    lines = _lines(_records(ROOT, PROMPT))
    derived = _derive(held, Writing(lines[0] + b"\n" + lines[1] + b"  \n" + lines[2] + b"\n"))
    assert derived.events.read_bytes() == b"".join(lines)
