"""Deriving a cassette's events file and its view from the files it keeps.

The harness here is made up. Its session is a directory with `log.jsonl`, each line of which
is an ATIF event written by hand, and its adapter is in this file. No harness is named and no
recorded session is read.
"""

import hashlib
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
from halley_sdk.session.derive import EVENTS, VERSIONS, VIEW, Derived, DeriveError, EventName, EventsGone, derive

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


# A cassette once it has been derived, and one that never was.
DERIVED = [".lock", "blobs", "raw", EVENTS, VIEW]
NOT_DERIVED = [".lock", "blobs", "raw"]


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
    assert _entries(held.directory) == DERIVED


def test_the_events_file_is_made_anew_from_everything_kept_each_time(held, record):
    record(PROMPT)
    _derive(held)
    record(PROMPT + REPLY + PROMPT_2)
    derived = _derive(held)
    assert derived.events.read_bytes() == b"".join(_lines(_records(ROOT, PROMPT + REPLY + PROMPT_2)))
    assert _entries(held.directory) == DERIVED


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


def _appends(staged):
    with open(staged, "ab") as file:
        file.write(b"written by the adapter")


def _appends_and_puts_the_times_back(staged):
    before = os.stat(staged)
    _appends(staged)
    os.utime(staged, ns=(before.st_atime_ns, before.st_mtime_ns))


def _empties(staged):
    open(staged, "wb").close()


def _sets_the_mode(staged):
    os.chmod(staged, 0o644)


def _sets_the_time(staged):
    os.utime(staged, ns=(1, 1))


def _replaces(staged):
    staged.with_name("new").write_bytes(b"another file under the staged name")
    os.replace(staged.with_name("new"), staged)


@pytest.mark.parametrize(
    "change", [_appends, _appends_and_puts_the_times_back, _empties, _sets_the_mode, _sets_the_time, _replaces, os.unlink]
)
@pytest.mark.parametrize("name", ["log.jsonl", "title.json", "notes/today.md"])
def test_an_adapter_that_changes_a_file_it_was_given_stops_deriving(tmp_path, held, record, change, name):
    record(PROMPT)
    title = tmp_path / "harness" / "title"
    title.write_bytes(b'{"title": "a session"}')
    notes = tmp_path / "harness" / "notes"
    notes.write_bytes(b"a file in a directory of the session's\n")
    with held.writing() as writer:
        writer.add_rewritten(ROOT, "title.json", title)
        writer.add_growing(ROOT, "notes/today.md", notes)
    last = _derive(held)
    last = (last.events.read_bytes(), last.view.read_bytes())

    class Changing(MadeUp):
        def import_path(self, source, destination, *, options=None):
            result = super().import_path(source, destination, options=options)
            change(source / name)
            return result

    with pytest.raises(DeriveError, match=f"changed 1 file\\(s\\) of session {ROOT} that it was given to read: {name}\\."):
        _derive(held, Changing())
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


def test_an_adapter_may_make_files_of_its_own_beside_the_ones_it_was_given(held, record):
    record(PROMPT)

    class Caching(MadeUp):
        def import_path(self, source, destination, *, options=None):
            (source / "cache").mkdir()
            (source / "cache" / "index").write_bytes(b"the adapter's own")
            os.chmod(source / "cache", 0o500)
            return super().import_path(source, destination, options=options)

    assert _steps(_derive(held, Caching()).view) == [(ROOT, "user", "hello")]
    assert _entries(held.directory) == DERIVED


class OneTrajectoryId(MadeUp):
    """An adapter that gives the trajectory of every session the same id."""

    def import_path(self, source, destination, *, options=None):
        records = _records(options.session_id, (source / "log.jsonl").read_bytes())
        atif.write_raw_records([records[0]] + [{**record, "trajectory_id": "main"} for record in records[1:]], destination)
        return ConvertResult()


def test_a_trajectory_id_that_two_sessions_events_share_stops_deriving(held, record):
    record(PROMPT)
    assert _steps(_derive(held, OneTrajectoryId()).view) == [("main", "user", "hello")]
    last = ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes())
    record(PROMPT_2, session_id=AFTER)
    with pytest.raises(DeriveError, match=f"sessions {ROOT} and {AFTER} both have a trajectory with the id 'main'"):
        _derive(held, OneTrajectoryId())
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


# ── When it cannot be made ────────────────────────────────────────────────


def test_a_cassette_that_holds_no_session_has_nothing_to_derive_from(held):
    with pytest.raises(DeriveError, match="holds no session's files"):
        _derive(held)
    assert _entries(held.directory) == NOT_DERIVED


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
def test_when_the_events_cannot_be_made_the_last_files_stay_and_nothing_is_left(held, record, adapter, message):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    last = _derive(held)
    last = (last.events.read_bytes(), last.view.read_bytes())
    record(PROMPT + REPLY)
    with pytest.raises(DeriveError, match=message):
        _derive(held, adapter)
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


@pytest.mark.parametrize("adapter, message", CANNOT, ids=CANNOT_IDS)
def test_when_the_first_events_cannot_be_made_there_is_no_events_file_and_no_view(held, record, adapter, message):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    with pytest.raises(DeriveError, match=message):
        _derive(held, adapter)
    assert _entries(held.directory) == NOT_DERIVED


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


# ── The view ──────────────────────────────────────────────────────────────


def _steps(view) -> list:
    """Each step of a view, in the order of the file: its trajectory, who it is from, and its text."""
    records = [json.loads(line) for line in view.read_bytes().splitlines()]
    return [
        (record["trajectory_id"], record["step"]["source"], record["step"]["content"][0]["text"])
        for record in records
        if record["type"] == "step"
    ]


def test_the_view_holds_the_session_s_steps_in_order(held, record):
    record(PROMPT + REPLY + PROMPT_2)
    derived = _derive(held)
    assert derived.view == held.directory / "session.atif.jsonl" == held.directory / VIEW
    assert _steps(derived.view) == [(ROOT, "user", "hello"), (ROOT, "agent", "hello to you"), (ROOT, "user", "and then")]
    assert atif.validate(derived.view) == []


def test_what_deriving_gives_says_how_many_steps_the_view_holds(held, record):
    record(PROMPT + REPLY + PROMPT_2)
    record(PROMPT, AFTER)
    assert _derive(held).steps == 4


def test_a_view_with_no_step_is_made_and_said_to_hold_none(held, record):
    record(b"")
    derived = _derive(held)
    assert derived.steps == 0
    assert _steps(derived.view) == []


def test_the_view_is_what_atif_makes_of_the_events_file(held, record):
    record(PROMPT + REPLY)
    record(PROMPT_2, session_id=AFTER)
    derived = _derive(held)
    assert derived.view.read_bytes() == atif.dumps(atif.consolidate(atif.load(derived.events)))


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_the_view_is_private_whatever_the_umask(held, record, umask, mask):
    record(PROMPT)
    umask(mask)
    assert _mode(_derive(held).view) == 0o600


def test_the_view_is_made_anew_with_the_events_file(held, record):
    record(PROMPT)
    _derive(held)
    record(PROMPT + REPLY)
    assert _steps(_derive(held).view) == [(ROOT, "user", "hello"), (ROOT, "agent", "hello to you")]


def test_each_session_of_the_cassette_is_a_trajectory_of_the_view(held, record):
    record(PROMPT)
    record(REPLY, session_id=BEFORE)
    record(PROMPT_2, session_id=AFTER)
    assert _steps(_derive(held).view) == [(ROOT, "user", "hello"), (BEFORE, "agent", "hello to you"), (AFTER, "user", "and then")]


class Unsound(MadeUp):
    """An adapter whose records are JSON objects that `atif` cannot read as events."""

    def import_path(self, source, destination, *, options=None):
        records = _records(options.session_id, PROMPT)
        del records[-1]["event"]["event_id"]
        atif.write_raw_records(records, destination)
        return ConvertResult()


def test_when_the_view_cannot_be_made_the_last_files_stay_and_nothing_is_left(held, record):
    record(PROMPT)
    last = _derive(held)
    last = (last.events.read_bytes(), last.view.read_bytes())
    record(PROMPT + REPLY)
    with pytest.raises(DeriveError, match="the view could not be made from the events") as raised:
        _derive(held, Unsound())
    assert isinstance(raised.value.__cause__, atif.AtifError)
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


def test_a_failure_of_atif_that_is_not_one_of_reading_a_record_is_a_failure_to_derive_too(held, record):
    record(PROMPT)
    lines = _lines(_records(ROOT, PROMPT))
    later = lines[0].replace(b"ATIF-v2.0", b"ATIF-v9.0")
    assert later != lines[0]
    with pytest.raises(DeriveError, match="the view could not be made from the events") as raised:
        _derive(held, Writing(later + b"".join(lines[1:])))
    assert type(raised.value.__cause__) is atif.UnsupportedVersionError
    assert _entries(held.directory) == NOT_DERIVED


# A line that Python reads as JSON and `atif` does not: it begins with a byte order mark, or
# holds half of a surrogate pair as raw bytes. As the last line, `atif` drops it with a warning.
UNREADABLE_TO_ATIF = [
    b"\xef\xbb\xbf" + _lines(_records(ROOT, PROMPT + REPLY))[-1],
    _lines(_records(ROOT, PROMPT + REPLY))[-1].replace(b"hello to you", b"hello \xed\xa0\x80"),
]


@pytest.mark.parametrize("last", UNREADABLE_TO_ATIF, ids=["a-byte-order-mark", "half-a-surrogate-pair"])
def test_a_last_line_that_atif_cannot_read_stops_deriving(held, record, last):
    record(PROMPT)
    before = _derive(held)
    before = (before.events.read_bytes(), before.view.read_bytes())
    json.loads(last)
    with pytest.raises(DeriveError, match="could not read the last line of the events"):
        _derive(held, Writing(b"".join(_lines(_records(ROOT, PROMPT + REPLY))[:-1]) + last))
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == before
    assert _entries(held.directory) == DERIVED


def test_an_adapter_s_own_finding_of_a_cut_last_line_does_not_stop_deriving(held, record):
    record(PROMPT)
    found = Finding("reader-truncated-tail", Severity.WARNING, "the harness's own log ends in a line cut short")
    derived = _derive(held, MadeUp(findings=[found]))
    assert derived.findings == (found,)
    assert _steps(derived.view) == [(ROOT, "user", "hello")]


def test_an_error_of_the_second_rename_comes_out_as_it_is_and_leaves_the_new_events_beside_the_last_view(held, record):
    record(PROMPT)
    last = _derive(held).view.read_bytes()
    record(PROMPT + REPLY)
    # A directory where the view goes: a file cannot be renamed onto it.
    os.rename(held.directory / VIEW, held.directory / "the-last-view")
    (held.directory / VIEW).mkdir()
    with pytest.raises(IsADirectoryError) as raised:
        _derive(held)
    assert not isinstance(raised.value, DeriveError)
    assert (held.directory / EVENTS).read_bytes() == b"".join(_lines(_records(ROOT, PROMPT + REPLY)))
    assert (held.directory / "the-last-view").read_bytes() == last
    assert _entries(held.directory) == sorted(DERIVED + ["the-last-view"])
    # A later run derives.
    (held.directory / VIEW).rmdir()
    assert _steps(_derive(held).view) == [(ROOT, "user", "hello"), (ROOT, "agent", "hello to you")]


def test_when_atif_reads_the_events_and_cannot_make_the_view_of_them_the_last_files_stay(held, record, monkeypatch):
    record(PROMPT)
    last = _derive(held)
    last = (last.events.read_bytes(), last.view.read_bytes())
    record(PROMPT + REPLY)

    def cannot(*arguments, **more):
        raise atif.AtifError("the events cannot be consolidated")

    monkeypatch.setattr(atif, "consolidate", cannot)
    with pytest.raises(DeriveError, match="the view could not be made from the events: the events cannot be consolidated"):
        _derive(held)
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


def test_when_the_first_view_cannot_be_made_there_is_no_events_file_either(held, record):
    record(PROMPT)
    with pytest.raises(DeriveError, match="the view could not be made from the events"):
        _derive(held, Unsound())
    assert _entries(held.directory) == NOT_DERIVED


def test_what_reading_and_consolidating_reported_is_given_back_after_the_adapter_s(held, record):
    record(PROMPT)
    found = Finding("made-up-odd-line", Severity.WARNING, "a line the adapter could not map")

    class Odd(MadeUp):
        """An adapter that writes a record of a type `atif` does not know, and the prompt twice."""

        def import_path(self, source, destination, *, options=None):
            records = _records(options.session_id, PROMPT + PROMPT)
            atif.write_raw_records(records[:2] + [{"type": "made-up", "note": "x"}] + records[2:], destination)
            return ConvertResult(findings=(found,))

    derived = _derive(held, Odd())
    assert derived.findings[0] == found
    # `atif` leaves the record it does not know out of the view, and keeps one of the two prompts.
    assert [(finding.rule_id, finding.severity) for finding in derived.findings[1:]] == [
        ("reader-skipped-unknown-record", Severity.INFO),
        ("consolidation-duplicate-event-id", Severity.WARNING),
    ]
    assert _steps(derived.view) == [(ROOT, "user", "hello")]
    # The events file still holds every line the adapter wrote.
    assert len(derived.events.read_bytes().splitlines()) == 5
    assert _entries(held.directory) == DERIVED


# ── The events Halley's entries name ──────────────────────────────────────

# An entry of Halley's names an event by trajectory id and event id. No entry is written yet,
# so these are the names entries would hold, written by hand.


def test_when_every_event_an_entry_names_is_there_the_files_are_made(held, record):
    record(PROMPT + REPLY)
    record(PROMPT_2, session_id=AFTER)
    named = [EventName(ROOT, "reply-1"), EventName(ROOT, f"{ROOT}:opened"), EventName(AFTER, "prompt-2")]
    derived = _derive(held, named=named)
    assert derived.events.read_bytes() == b"".join(_lines(_records(ROOT, PROMPT + REPLY)) + _lines(_records(AFTER, PROMPT_2))[1:])
    assert _entries(held.directory) == DERIVED


def test_when_an_event_an_entry_names_is_gone_the_last_files_stay_and_the_names_are_said(held, record):
    record(PROMPT + REPLY)
    last = _derive(held, named=[EventName(ROOT, "reply-1")])
    last = (last.events.read_bytes(), last.view.read_bytes())

    class Renaming(MadeUp):
        """A later version of the adapter, which gives the reply another id."""

        def import_path(self, source, destination, *, options=None):
            result = super().import_path(source, destination, options=options)
            destination.write_bytes(destination.read_bytes().replace(b'"reply-1"', b'"reply-one"'))
            return result

    named = [EventName(ROOT, "prompt-1"), EventName(ROOT, "reply-1"), EventName(ROOT, "savepoint-9")]
    with pytest.raises(EventsGone) as raised:
        _derive(held, Renaming(), named=named)
    assert raised.value.names == (EventName(ROOT, "reply-1"), EventName(ROOT, "savepoint-9"))
    assert isinstance(raised.value, DeriveError)
    assert "'reply-1'" in str(raised.value) and "'savepoint-9'" in str(raised.value) and "'prompt-1'" not in str(raised.value)
    assert ((held.directory / EVENTS).read_bytes(), (held.directory / VIEW).read_bytes()) == last
    assert _entries(held.directory) == DERIVED


def test_when_an_event_an_entry_names_was_never_there_no_file_is_made(held, record):
    record(PROMPT)
    with pytest.raises(EventsGone):
        _derive(held, named=[EventName(ROOT, "reply-1")])
    assert _entries(held.directory) == NOT_DERIVED


def test_an_event_of_the_same_id_in_another_trajectory_is_not_the_event_named(held, record):
    record(PROMPT)
    record(REPLY, session_id=AFTER)
    with pytest.raises(EventsGone) as raised:
        _derive(held, named=[EventName(AFTER, "prompt-1"), EventName(ROOT, "reply-1"), EventName(ROOT, "prompt-1")])
    assert raised.value.names == (EventName(AFTER, "prompt-1"), EventName(ROOT, "reply-1"))


def test_an_event_is_named_by_its_trajectory_which_need_not_be_its_session(held, record):
    record(PROMPT)

    class WithRun(MadeUp):
        """An adapter whose session has a second trajectory, a run of its own with one step."""

        def import_path(self, source, destination, *, options=None):
            run = [
                {**record, "trajectory_id": "run-1"}
                for record in _records(options.session_id, _event("run-step-1", 4, "agent", "done"))[1:]
            ]
            run[0]["event"]["event_id"] = "run-1:opened"
            atif.write_raw_records(_records(options.session_id, PROMPT) + run, destination)
            return ConvertResult()

    derived = _derive(held, WithRun(), named=[EventName("run-1", "run-step-1"), EventName(ROOT, "prompt-1")])
    assert _steps(derived.view) == [(ROOT, "user", "hello"), ("run-1", "agent", "done")]
    with pytest.raises(EventsGone) as raised:
        _derive(held, WithRun(), named=[EventName(ROOT, "run-step-1")])
    assert raised.value.names == (EventName(ROOT, "run-step-1"),)


def test_an_event_that_changes_only_its_session_has_no_trajectory_and_cannot_be_named(held, record):
    record(PROMPT)

    class Retitling(MadeUp):
        """An adapter that also writes a session's title, as ATIF has it: an event with no trajectory id."""

        def import_path(self, source, destination, *, options=None):
            title = {
                "type": "event",
                "session_id": options.session_id,
                "event": {"event_id": "title-1", "timestamp": "2026-01-05T10:00:05.000Z", "session": {"title": "a session"}},
            }
            atif.write_raw_records(_records(options.session_id, PROMPT) + [title], destination)
            return ConvertResult()

    derived = _derive(held, Retitling(), named=[EventName(ROOT, "prompt-1")])
    assert atif.validate(derived.events) == []
    for name in (EventName(ROOT, "title-1"), EventName(None, "title-1")):
        with pytest.raises(EventsGone) as raised:
            _derive(held, Retitling(), named=[name])
        assert raised.value.names == (name,)


@pytest.mark.parametrize("last", UNREADABLE_TO_ATIF, ids=["a-byte-order-mark", "half-a-surrogate-pair"])
def test_an_event_in_a_line_that_atif_cannot_read_is_not_held(held, record, last):
    record(PROMPT)
    with pytest.raises(DeriveError) as raised:
        _derive(held, Writing(b"".join(_lines(_records(ROOT, PROMPT + REPLY))[:-1]) + last), named=[EventName(ROOT, "reply-1")])
    assert not isinstance(raised.value, EventsGone)
    assert _entries(held.directory) == NOT_DERIVED


def test_an_event_named_twice_is_said_once(held, record):
    record(PROMPT)
    gone = EventName(ROOT, "reply-1")
    with pytest.raises(EventsGone) as raised:
        _derive(held, named=iter([gone, EventName(ROOT, "prompt-1"), gone]))
    assert raised.value.names == (gone,)


def test_a_record_that_is_not_an_event_does_not_hold_an_event_named(held, record):
    record(PROMPT)

    class Noting(MadeUp):
        """An adapter that also writes a record of its own kind, which is not an event."""

        def import_path(self, source, destination, *, options=None):
            note = {
                "type": "extension",
                "session_id": options.session_id,
                "trajectory_id": options.session_id,
                "extension": {"namespace": "org.example.made-up", "data": {"event_id": "note-1"}},
                "event": {"event_id": "note-1"},
            }
            atif.write_raw_records(_records(options.session_id, PROMPT) + [note], destination)
            return ConvertResult()

    assert _entries(_derive(held, Noting()).events.parent) == DERIVED
    with pytest.raises(EventsGone) as raised:
        _derive(held, Noting(), named=[EventName(ROOT, "note-1")])
    assert raised.value.names == (EventName(ROOT, "note-1"),)


# ── A file the harness rewrites ───────────────────────────────────────────

TITLE_1 = b'{"title": "a session"}\n'
TITLE_2 = b'{"title": "a session about retries"}\n'


@pytest.fixture
def retitle(tmp_path, held, record):
    """Bring the made-up harness's `title.json`, which it writes anew, into the cassette as it now is."""

    def retitle(title: bytes, session_id: str = ROOT) -> None:
        file = tmp_path / "harness" / f"{session_id}.title"
        file.write_bytes(title)
        with held.writing() as writer:
            writer.add_rewritten(session_id, "title.json", file)

    return retitle


class Titled(MadeUp):
    """The made-up adapter, reading the title too. The event it makes of the file names the version read."""

    def import_path(self, source, destination, *, options=None):
        super().import_path(source, destination, options=options)
        records = _records(options.session_id, (source / "log.jsonl").read_bytes())
        version = options.adapter_options[VERSIONS]["title.json"]
        records[1]["event"]["trajectory"].update(
            title=json.loads((source / "title.json").read_bytes())["title"],
            extensions={
                "org.example.made-up": {
                    "file": "title.json",
                    "version": version["number"],
                    "digest": f"urn:sha256:{version['sha256']}",
                }
            },
        )
        atif.write_raw_records(records, destination)
        return ConvertResult()


def test_the_adapter_is_told_which_version_of_a_rewritten_file_it_is_given(held, record, retitle):
    record(PROMPT)
    retitle(TITLE_1)
    retitle(TITLE_2)
    adapter = MadeUp()
    _derive(held, adapter)
    [(_, files, options)] = adapter.calls
    assert files == {"log.jsonl": PROMPT, "title.json": TITLE_2}
    assert VERSIONS == "halley.versions"
    assert options.adapter_options == {
        "halley.versions": {"title.json": {"number": 2, "sha256": hashlib.sha256(TITLE_2).hexdigest()}}
    }


def test_each_session_s_adapter_call_is_told_of_its_own_files(held, record, retitle):
    record(PROMPT)
    record(PROMPT_2, session_id=AFTER)
    retitle(TITLE_1, session_id=AFTER)
    adapter = MadeUp()
    _derive(held, adapter)
    assert [(options.session_id, options.adapter_options) for _, _, options in adapter.calls] == [
        (ROOT, {"halley.versions": {}}),
        (AFTER, {"halley.versions": {"title.json": {"number": 1, "sha256": hashlib.sha256(TITLE_1).hexdigest()}}}),
    ]


def test_an_event_made_from_a_rewritten_file_can_name_the_file_the_version_s_number_and_its_digest(held, record, retitle):
    record(PROMPT)
    retitle(TITLE_1)
    retitle(TITLE_2)
    retitle(TITLE_1)
    derived = _derive(held, Titled())
    opened = json.loads(derived.events.read_bytes().splitlines()[1])["event"]
    assert opened["trajectory"]["title"] == "a session"
    # The file changed back to what it was: the digest is the first version's, the number is not.
    assert opened["trajectory"]["extensions"]["org.example.made-up"] == {
        "file": "title.json",
        "version": 3,
        "digest": f"urn:sha256:{hashlib.sha256(TITLE_1).hexdigest()}",
    }
    assert atif.validate(derived.events) == [] and atif.validate(derived.view) == []
