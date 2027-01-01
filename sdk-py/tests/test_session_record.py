"""`record`: a session of a harness is brought into its cassette, and its events and view are made.

The harness here is made up. A session of it is a directory with `log.jsonl`, each line an
ATIF event written by hand, and `settings.json`. Its plugin and its adapter are in this file.
No harness is named and no recorded session is read.
"""

import contextlib
import json
import os
import stat
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

atif = pytest.importorskip("atif", reason="a session is recorded with the atif package, which needs Python 3.12")
pytest.importorskip("pydantic", reason="atif validates with pydantic")

from atif.adapters import ConvertResult
from atif.findings import Finding, Severity

from halley_sdk.session import cassette, plugin
from halley_sdk.session import record as record_module
from halley_sdk.session.cassette import Added, Cassette, CassetteBusy, InsideWorkTree
from halley_sdk.session.derive import EVENTS, VIEW, DeriveError
from halley_sdk.session.plugin import NoSession, PluginError
from halley_sdk.session.record import Note, Recorded, RecordError, record

SESSION = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"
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


class MadeUpAdapter:
    """The adapter of the made-up harness: the log's lines are the session's events."""

    def __init__(self, findings=()):
        self.findings = tuple(findings)

    def import_path(self, source, destination, *, options=None):
        opened = {
            "event_id": f"{options.session_id}:opened",
            "timestamp": "2026-01-05T10:00:00.000Z",
            "trajectory": {"agent": {"name": "made-up"}},
        }
        events = [opened] + [json.loads(line) for line in (source / "log.jsonl").read_bytes().splitlines()]
        atif.write_raw_records(
            [OPENING]
            + [
                {"type": "event", "session_id": options.session_id, "trajectory_id": options.session_id, "event": event}
                for event in events
            ],
            destination,
        )
        return ConvertResult(records_written=len(events), findings=self.findings)


class MadeUpPlugin:
    """The plugin of the made-up harness. A test may put other files in `growing` and `rewritten`."""

    def __init__(self, store: Path):
        self.store = store
        self.made = MadeUpAdapter()
        self.growing = {"log.jsonl": "log.jsonl"}
        self.rewritten = {"settings.json": "settings.json"}

    def session_files(self, session_id):
        directory = self.store / session_id
        if not directory.is_dir():
            return None
        return SimpleNamespace(
            growing={name: directory / at for name, at in self.growing.items()},
            rewritten={name: directory / at for name, at in self.rewritten.items()},
        )

    def adapter(self):
        return self.made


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
def harness(tmp_path, monkeypatch):
    """The made-up harness with one session, and its plugin found for the name `made-up`."""
    store = tmp_path / "harness"
    (store / SESSION).mkdir(parents=True)
    (store / SESSION / "log.jsonl").write_bytes(PROMPT)
    (store / SESSION / "settings.json").write_text('{"theme": "dark"}')
    made = MadeUpPlugin(store)
    asked = []

    def find(name):
        asked.append(name)
        if name != "made-up":
            raise PluginError(f"no plugin for the harness {name!r}")
        return plugin.Plugin(name, made)

    monkeypatch.setattr(plugin, "find", find)
    made.asked = asked
    made.session = store / SESSION
    return made


@pytest.fixture
def sessions(tmp_path):
    return tmp_path / "sessions"


def _outcomes(recorded: Recorded) -> list:
    return [(one.name, one.outcome) for one in recorded.added]


def _kinds(recorded: Recorded) -> list:
    return [note.kind for note in recorded.notes]


def _steps(view: Path) -> list:
    return [step.content[0].text for trajectory in atif.load(view).trajectories for step in trajectory.steps]


# ── A session is brought in ───────────────────────────────────────────────


def test_a_session_is_brought_into_a_cassette_named_by_its_id(harness, sessions):
    recorded = record("made-up", SESSION, sessions=sessions)

    held = Cassette(sessions, SESSION)
    assert recorded.cassette == held.directory
    assert harness.asked == ["made-up"]
    assert _outcomes(recorded) == [("log.jsonl", "copied"), ("settings.json", "copied")]
    assert held.growing(SESSION, "log.jsonl").read_bytes() == PROMPT
    assert [path.read_text() for path in held.versions(SESSION, "settings.json")] == ['{"theme": "dark"}']
    assert recorded.derived.events == held.directory / EVENTS
    assert recorded.derived.view == held.directory / VIEW
    assert _steps(recorded.derived.view) == ["hello"]
    assert recorded.notes == ()


def test_the_cassette_is_in_the_sessions_directory_when_none_is_given(harness, tmp_path, monkeypatch):
    monkeypatch.setenv("HALLEY_SESSIONS_DIR", str(tmp_path / "named"))

    recorded = record("made-up", SESSION)

    assert recorded.cassette == tmp_path / "named" / SESSION


def test_run_again_it_adds_what_the_files_have_gained(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    with open(harness.session / "log.jsonl", "ab") as log:
        log.write(REPLY)

    again = record("made-up", SESSION, sessions=sessions)

    assert again.added == (Added("log.jsonl", "grew", len(REPLY)), Added("settings.json", "unchanged", 0))
    assert _steps(again.derived.view) == ["hello", "hello to you"]

    (harness.session / "settings.json").write_text('{"theme": "light"}')
    third = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(third) == [("log.jsonl", "unchanged"), ("settings.json", "new version")]
    assert len(Cassette(sessions, SESSION).versions(SESSION, "settings.json")) == 2
    assert third.notes == ()


def test_the_files_that_only_grow_are_added_first_and_each_kind_in_the_order_of_the_names(harness, sessions):
    for name in ("b.jsonl", "a.jsonl", "z.json", "m.json"):
        (harness.session / name).write_text("x")
    harness.growing.update({"b.jsonl": "b.jsonl", "a.jsonl": "a.jsonl"})
    harness.rewritten.update({"z.json": "z.json", "m.json": "m.json"})

    recorded = record("made-up", SESSION, sessions=sessions)

    assert [one.name for one in recorded.added] == ["a.jsonl", "b.jsonl", "log.jsonl", "m.json", "settings.json", "z.json"]


# ── What stops it before anything is made ─────────────────────────────────


def test_a_harness_with_no_plugin_is_refused_and_nothing_is_made(harness, sessions):
    with pytest.raises(PluginError, match="no plugin for the harness 'another'"):
        record("another", SESSION, sessions=sessions)
    assert not sessions.exists()


def test_a_session_the_harness_does_not_have_is_refused_and_nothing_is_made(harness, sessions):
    with pytest.raises(NoSession):
        record("made-up", "a-session-it-does-not-have", sessions=sessions)
    assert not sessions.exists()


def test_a_plugin_without_an_adapter_is_refused_before_anything_is_made(harness, sessions):
    harness.adapter = None

    with pytest.raises(PluginError, match="has no `adapter`"):
        record("made-up", SESSION, sessions=sessions)
    assert not sessions.exists()


def test_a_session_with_no_files_is_refused_and_nothing_is_made(harness, sessions):
    harness.growing, harness.rewritten = {}, {}

    with pytest.raises(RecordError, match="gave no files for session"):
        record("made-up", SESSION, sessions=sessions)
    assert not sessions.exists()


@pytest.mark.parametrize("what", ["name", "path"])
def test_a_name_or_a_path_that_cannot_be_handed_to_the_system_is_refused_and_nothing_is_made(harness, sessions, what):
    # A surrogate that stands for no byte. One that does, as `os.fsdecode` makes, is a path.
    odd = "odd-\ud800.jsonl"
    harness.growing = {odd: "log.jsonl"} if what == "name" else {"log.jsonl": odd}

    with pytest.raises(RecordError, match=f"the {what} .* cannot be the path of a file on this system"):
        record("made-up", SESSION, sessions=sessions)
    assert not sessions.exists()


@pytest.mark.parametrize("session_id", [".hidden", "../elsewhere", "a/b", ""])
def test_a_session_id_that_cannot_name_a_cassette_is_refused_before_the_plugin_is_asked(harness, sessions, session_id):
    with pytest.raises(cassette.CassetteError):
        record("made-up", session_id, sessions=sessions)
    assert harness.asked == []
    assert not sessions.exists()


@pytest.mark.parametrize("given", ["sessions", "./sessions", "/tmp/a\0b", "/tmp/odd-\ud800", b"/tmp/bytes", 7])
def test_a_sessions_directory_that_is_not_an_absolute_path_is_refused_before_the_plugin_is_asked(harness, given):
    with pytest.raises(RecordError, match="is not an absolute path"):
        record("made-up", SESSION, sessions=given)
    assert harness.asked == []


def test_with_no_home_to_look_in_the_sessions_directory_is_asked_for_by_name(harness, monkeypatch):
    def no_home():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(record_module, "sessions_dir", no_home)

    with pytest.raises(RecordError, match="cannot be found: Could not determine home directory. Name one with HALLEY_SESSIONS_DIR"):
        record("made-up", SESSION)
    assert harness.asked == []


def test_a_cassette_directory_that_is_a_loop_of_links_is_refused(harness, sessions):
    sessions.mkdir()
    (sessions / SESSION).symlink_to(sessions / SESSION)

    with pytest.raises(RecordError):
        record("made-up", SESSION, sessions=sessions)


def test_a_sessions_directory_may_be_given_as_text(harness, sessions):
    assert record("made-up", SESSION, sessions=str(sessions)).cassette == sessions / SESSION


def test_a_cassette_inside_a_work_tree_is_refused(harness, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "--quiet", str(repo)], check=True)

    with pytest.raises(InsideWorkTree):
        record("made-up", SESSION, sessions=repo / "sessions")
    assert not (repo / "sessions").exists()


# ── What stops it once the cassette is held ───────────────────────────────


def _derived_files(sessions) -> tuple:
    directory = Cassette(sessions, SESSION).directory
    return (directory / EVENTS).read_bytes(), (directory / VIEW).read_bytes()


def test_a_file_whose_kind_changed_is_refused_and_nothing_is_added(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    before = _derived_files(sessions)
    with open(harness.session / "log.jsonl", "ab") as log:
        log.write(REPLY)
    harness.growing, harness.rewritten = {}, {"log.jsonl": "log.jsonl", "settings.json": "settings.json"}

    with pytest.raises(RecordError, match="keeps the file 'log.jsonl' .* as one that only grows, and the plugin now gives it as one the harness rewrites"):
        record("made-up", SESSION, sessions=sessions)

    held = Cassette(sessions, SESSION)
    assert held.growing(SESSION, "log.jsonl").read_bytes() == PROMPT
    assert held.versions(SESSION, "log.jsonl") == []
    assert _derived_files(sessions) == before

    harness.growing, harness.rewritten = {"log.jsonl": "log.jsonl", "settings.json": "settings.json"}, {}
    with pytest.raises(RecordError, match="as one the harness rewrites, and the plugin now gives it as one that only grows"):
        record("made-up", SESSION, sessions=sessions)


@pytest.mark.parametrize("kept, given", [("runs", "runs/1.jsonl"), ("runs/1.jsonl", "runs")])
@pytest.mark.parametrize("given_as", ["growing", "rewritten"])
def test_a_name_that_lies_where_the_directory_of_a_kept_file_is_is_refused(harness, sessions, kept, given, given_as):
    (harness.session / "one").write_text("x")
    harness.growing = {"log.jsonl": "log.jsonl", kept: "one"}
    record("made-up", SESSION, sessions=sessions)
    harness.growing = {"log.jsonl": "log.jsonl"}
    getattr(harness, given_as)[given] = "one"

    with pytest.raises(RecordError, match="one kept in .* and one now given by the plugin") as refused:
        record("made-up", SESSION, sessions=sessions)

    assert "'runs' and 'runs/1.jsonl'" in str(refused.value)
    held = Cassette(sessions, SESSION)
    assert held.growing_names(SESSION) == sorted(["log.jsonl", kept])
    assert held.rewritten_names(SESSION) == ["settings.json"]


def test_a_cassette_that_cannot_be_made_stops_the_run_as_a_record_error(harness, tmp_path):
    (tmp_path / "a-file").write_text("not a directory")

    with pytest.raises(RecordError, match="could not be written") as refused:
        record("made-up", SESSION, sessions=tmp_path / "a-file")

    assert isinstance(refused.value.__cause__, OSError)


def test_a_cassette_another_writer_holds_is_given_up_on_after_the_wait(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    before = _derived_files(sessions)
    with open(harness.session / "log.jsonl", "ab") as log:
        log.write(REPLY)

    with Cassette(sessions, SESSION).writing():
        with pytest.raises(CassetteBusy):
            record("made-up", SESSION, sessions=sessions, wait=0.1)

    assert Cassette(sessions, SESSION).growing(SESSION, "log.jsonl").read_bytes() == PROMPT
    assert _derived_files(sessions) == before


def test_the_wait_for_a_held_cassette_is_a_minute_unless_another_is_given(harness, sessions, monkeypatch):
    waits = []
    writing = Cassette.writing

    def seen(self, wait=None):
        waits.append(wait)
        return writing(self, wait=wait)

    monkeypatch.setattr(Cassette, "writing", seen)
    record("made-up", SESSION, sessions=sessions)
    record("made-up", SESSION, sessions=sessions, wait=3)
    record("made-up", SESSION, sessions=sessions, wait=None)

    assert waits == [60.0, 3, None]


def test_a_wait_that_is_not_a_number_of_seconds_is_refused(harness, sessions):
    with pytest.raises(cassette.CassetteError, match="is not an int or a float of seconds"):
        record("made-up", SESSION, sessions=sessions, wait=float("nan"))
    assert not sessions.exists()


def test_events_that_cannot_be_derived_stop_the_run_and_the_files_stay(harness, sessions):
    (harness.session / "log.jsonl").write_bytes(b"not an event\n")

    with pytest.raises(DeriveError):
        record("made-up", SESSION, sessions=sessions)

    held = Cassette(sessions, SESSION)
    assert held.growing(SESSION, "log.jsonl").read_bytes() == b"not an event\n"
    assert not (held.directory / EVENTS).exists()


def test_a_cassette_that_cannot_be_written_stops_the_run_as_a_record_error(harness, sessions, monkeypatch):
    def full(*arguments, **more):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(record_module, "derive", full)

    with pytest.raises(RecordError, match="could not be written: .*No space left on device"):
        record("made-up", SESSION, sessions=sessions)


# ── What it says and goes on ──────────────────────────────────────────────


def test_a_log_that_no_longer_begins_with_the_copy_is_said_and_the_rest_is_recorded(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    (harness.session / "log.jsonl").write_bytes(REPLY)
    (harness.session / "settings.json").write_text('{"theme": "light"}')

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [("log.jsonl", "diverged"), ("settings.json", "new version")]
    assert recorded.notes == (
        Note(
            "diverged",
            "The file 'log.jsonl' no longer begins with the copy the cassette has, which was left as it was. "
            "Nothing was added to it.",
        ),
    )
    assert Cassette(sessions, SESSION).growing(SESSION, "log.jsonl").read_bytes() == PROMPT
    assert _steps(recorded.derived.view) == ["hello"]


def test_a_file_that_does_not_hold_still_is_said_and_left_for_a_later_run(harness, sessions, monkeypatch):
    readings = iter(range(100))
    monkeypatch.setattr(cassette, "_sha256_of", lambda source: f"another-{next(readings)}")

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [("log.jsonl", "copied"), ("settings.json", "unsettled")]
    assert recorded.notes == (
        Note("unsettled", "The file 'settings.json' did not hold still while it was read, and was left for a later run."),
    )
    assert Cassette(sessions, SESSION).versions(SESSION, "settings.json") == []


def test_a_kept_file_the_plugin_no_longer_gives_is_said_and_its_copy_stays(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    harness.rewritten = {}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [("log.jsonl", "unchanged")]
    assert recorded.notes == (
        Note(
            "no longer given",
            "The cassette keeps the file 'settings.json', which the plugin no longer gives for the session. Its copy stays.",
        ),
    )
    assert len(Cassette(sessions, SESSION).versions(SESSION, "settings.json")) == 1


def test_an_error_the_adapter_reports_is_said_and_a_warning_is_not(harness, sessions):
    harness.made.findings = (
        Finding(rule_id="made-up-lost", severity=Severity.ERROR, message="a line could not be read"),
        Finding(rule_id="made-up-odd", severity=Severity.WARNING, message="a line looked odd"),
    )

    recorded = record("made-up", SESSION, sessions=sessions)

    assert recorded.notes == (
        Note("error finding", "Making the events reported an error: made-up-lost: a line could not be read"),
    )
    assert [finding.rule_id for finding in recorded.derived.findings][:2] == ["made-up-lost", "made-up-odd"]


def test_a_view_with_no_step_is_said(harness, sessions):
    (harness.session / "log.jsonl").write_bytes(b"")

    recorded = record("made-up", SESSION, sessions=sessions)

    assert recorded.notes == (
        Note("no step", "The view holds no step: the adapter made no event with a step from the session's files."),
    )


def test_a_directory_the_run_could_not_remove_is_said(harness, sessions, monkeypatch):
    def stuck(directory):
        raise OSError(16, "Device or resource busy")

    monkeypatch.setattr(cassette, "_remove_tree", stuck)

    recorded = record("made-up", SESSION, sessions=sessions)

    (left,) = [path.name for path in recorded.cassette.glob(".tmp-*")]
    assert recorded.notes == (
        Note(
            "left behind",
            f"What the run worked in could not be removed from {recorded.cassette}: {left}. "
            "The next writer removes it, or says why it cannot.",
        ),
    )
    assert _steps(recorded.derived.view) == ["hello"]


def test_what_is_left_is_looked_for_while_the_cassette_is_still_held(harness, sessions, monkeypatch):
    # Once the cassette is let go, a directory there can be another writer's, at work.
    writing = Cassette.writing
    state = {}

    @contextlib.contextmanager
    def then_another_writer(self, wait=None):
        with writing(self, wait=wait) as writer:
            yield writer
        (self.directory / ".tmp-of-another-writer").mkdir()
        state["made"] = True

    monkeypatch.setattr(Cassette, "writing", then_another_writer)

    recorded = record("made-up", SESSION, sessions=sessions)

    assert state == {"made": True}
    assert recorded.notes == ()


# ── A file that cannot be added ───────────────────────────────────────────


def test_a_file_that_cannot_be_read_is_said_and_every_other_file_is_added(harness, sessions):
    (harness.session / "a.jsonl").write_text("x")
    harness.growing = {"a.jsonl": "a.jsonl", "gone.jsonl": "gone.jsonl", "log.jsonl": "log.jsonl"}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [
        ("a.jsonl", "copied"), ("gone.jsonl", "not added"), ("log.jsonl", "copied"), ("settings.json", "copied"),
    ]
    (note,) = recorded.notes
    assert note.kind == "not added"
    assert note.text.startswith(f"The file 'gone.jsonl', at {harness.session / 'gone.jsonl'}, was not added: ")
    assert "No such file or directory" in note.text
    assert Cassette(sessions, SESSION).growing_names(SESSION) == ["a.jsonl", "log.jsonl"]
    assert _steps(recorded.derived.view) == ["hello"]


def test_a_file_that_cannot_be_read_turn_after_turn_does_not_lose_the_versions_of_the_files_after_it(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    (harness.session / "log.jsonl").unlink()
    for turn in (1, 2, 3):
        (harness.session / "settings.json").write_text(f'{{"turn": {turn}}}')
        assert _kinds(record("made-up", SESSION, sessions=sessions)) == ["not added"]

    kept = [path.read_text() for path in Cassette(sessions, SESSION).versions(SESSION, "settings.json")]
    assert kept == ['{"theme": "dark"}', '{"turn": 1}', '{"turn": 2}', '{"turn": 3}']


@pytest.mark.parametrize("what", ["a directory", "a fifo"])
def test_what_is_not_a_regular_file_is_not_opened(harness, sessions, what):
    if what == "a directory":
        (harness.session / "odd").mkdir()
    else:
        os.mkfifo(harness.session / "odd")
    harness.rewritten = {"odd": "odd", "settings.json": "settings.json"}

    recorded = record("made-up", SESSION, sessions=sessions, wait=0)

    assert _outcomes(recorded) == [("log.jsonl", "copied"), ("odd", "not added"), ("settings.json", "copied")]
    assert [note.text for note in recorded.notes] == [
        f"The file 'odd', at {harness.session / 'odd'}, was not added: it is not a regular file."
    ]


def test_a_link_to_a_regular_file_is_added(harness, sessions):
    (harness.session / "link.json").symlink_to(harness.session / "settings.json")
    harness.rewritten = {"link.json": "link.json"}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [("log.jsonl", "copied"), ("link.json", "copied")]
    (version,) = Cassette(sessions, SESSION).versions(SESSION, "link.json")
    assert stat.S_ISREG(os.lstat(version).st_mode)


def test_a_name_with_a_part_too_long_for_the_file_system_is_said_and_not_kept(harness, sessions):
    long = "n" * 300
    (harness.session / "one").write_text("x")
    harness.growing = {"log.jsonl": "log.jsonl", long: "one"}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _kinds(recorded) == ["not added"]
    assert "File name too long" in recorded.notes[0].text
    assert Cassette(sessions, SESSION).growing_names(SESSION) == ["log.jsonl"]
    assert _steps(recorded.derived.view) == ["hello"]


def _name_of(length: int) -> str:
    """A name of this many characters, in parts of 200 at the most."""
    name = (("p" * 200 + "/") * (length // 201 + 1))[:length]
    return name[:-1] + "p" if name.endswith("/") else name


def _room(held: Cassette) -> int:
    """How many bytes the longest path leaves after the cassette's directory and the session's id."""
    longest = os.pathconf(held.directory.parent.parent, "PC_PATH_MAX")
    return longest - len(os.fsencode(str(held.directory))) - len(SESSION)


def test_a_name_that_could_be_kept_and_not_staged_is_not_kept(harness, sessions):
    # Every part is short enough, and the path the file would be kept at fits. The path it
    # is staged at for the adapter is longer, and a name is taken only with room for that.
    held = Cassette(sessions, SESSION)
    long = _name_of(_room(held) - 127)
    assert len(str(held.growing(SESSION, long))) < os.pathconf(harness.store, "PC_PATH_MAX")
    (harness.session / "one").write_text("x")
    harness.growing = {"log.jsonl": "log.jsonl", long: "one"}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert [note.text for note in recorded.notes] == [
        f"The file {long!r}, at {harness.session / 'one'}, was not added: its name is too long to keep "
        f"and to stage under {held.directory}."
    ]
    assert held.growing_names(SESSION) == ["log.jsonl"]
    assert _kinds(record("made-up", SESSION, sessions=sessions)) == ["not added"]


@pytest.mark.parametrize("kind", ["growing", "rewritten"])
def test_the_longest_name_that_is_taken_is_kept_staged_and_derived(harness, sessions, kind):
    held = Cassette(sessions, SESSION)
    long = _name_of(_room(held) - 128)
    (harness.session / "one").write_text("x")
    getattr(harness, kind)[long] = "one"

    recorded = record("made-up", SESSION, sessions=sessions)

    assert recorded.notes == ()
    assert (long, "copied") in _outcomes(recorded)
    assert _steps(recorded.derived.view) == ["hello"]
    assert record("made-up", SESSION, sessions=sessions).notes == ()


def test_where_the_system_gives_no_longest_path_a_name_of_some_length_is_still_taken(harness, sessions, monkeypatch):
    long = _name_of(300)
    (harness.session / "one").write_text("x")
    harness.growing = {"log.jsonl": "log.jsonl", long: "one"}

    def unknown(path, name):
        raise OSError(22, "Invalid argument")

    monkeypatch.setattr(os, "pathconf", unknown)

    recorded = record("made-up", SESSION, sessions=sessions)

    assert recorded.notes == ()
    assert (long, "copied") in _outcomes(recorded)


def test_a_file_whose_adding_fails_part_way_is_said_to_be_not_added_or_not_in_full(harness, sessions, monkeypatch):
    add = cassette.Writer.add_growing

    def fails(self, session_id, name, source):
        if name == "a.jsonl":
            raise OSError(5, "Input/output error")
        return add(self, session_id, name, source)

    monkeypatch.setattr(cassette.Writer, "add_growing", fails)
    (harness.session / "a.jsonl").write_text("x")
    harness.growing = {"a.jsonl": "a.jsonl", "log.jsonl": "log.jsonl"}

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _outcomes(recorded) == [("a.jsonl", "not added"), ("log.jsonl", "copied"), ("settings.json", "copied")]
    assert recorded.notes == (
        Note(
            "not added",
            f"The file 'a.jsonl', at {harness.session / 'a.jsonl'}, could not be added, or not all of it: "
            "[Errno 5] Input/output error.",
        ),
    )


def test_a_first_run_in_which_no_file_can_be_added_says_why_there_is_nothing_to_derive_from(harness, sessions):
    (harness.session / "log.jsonl").unlink()
    harness.rewritten = {}

    with pytest.raises(RecordError, match="holds no session's files") as refused:
        record("made-up", SESSION, sessions=sessions)

    assert [note.kind for note in refused.value.notes] == ["not added"]
    assert "Before that, the run noted: The file 'log.jsonl', at " in str(refused.value)
    assert "No such file or directory" in str(refused.value)
    assert isinstance(refused.value.__cause__, DeriveError)


@pytest.mark.parametrize(
    "error, says",
    [
        (OSError(28, "No space left on device"), "could not be written: [Errno 28] No space left on device. Before that"),
        (cassette.CassetteError("a file of the cassette could not be staged"), "could not be staged. Before that"),
    ],
)
def test_a_run_that_stops_as_it_derives_carries_what_it_had_noted(harness, sessions, monkeypatch, error, says):
    record("made-up", SESSION, sessions=sessions)
    harness.rewritten = {}

    def stops(*arguments, **more):
        raise error

    monkeypatch.setattr(record_module, "derive", stops)

    with pytest.raises(RecordError) as refused:
        record("made-up", SESSION, sessions=sessions)

    assert says in str(refused.value)
    assert str(refused.value).endswith(
        "the run noted: The cassette keeps the file 'settings.json', which the plugin no longer gives for the session. "
        "Its copy stays."
    )
    assert [note.kind for note in refused.value.notes] == ["no longer given"]
    assert refused.value.__cause__ is error


def test_a_run_that_stops_with_nothing_noted_carries_no_notes(harness, sessions, monkeypatch):
    def stops(*arguments, **more):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(record_module, "derive", stops)

    with pytest.raises(RecordError) as refused:
        record("made-up", SESSION, sessions=sessions)

    assert refused.value.notes == ()
    assert "Before that" not in str(refused.value)


def test_the_notes_come_in_one_order(harness, sessions):
    record("made-up", SESSION, sessions=sessions)
    (harness.session / "log.jsonl").write_bytes(REPLY)
    harness.growing = {"gone.jsonl": "gone.jsonl", "log.jsonl": "log.jsonl"}
    harness.rewritten = {}
    harness.made.findings = (Finding(rule_id="made-up-lost", severity=Severity.ERROR, message="a line could not be read"),)

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _kinds(recorded) == ["no longer given", "not added", "diverged", "error finding"]


def test_an_error_finding_that_names_no_rule_is_said_all_the_same(harness, sessions):
    harness.made.findings = (SimpleNamespace(severity=Severity.ERROR),)

    recorded = record("made-up", SESSION, sessions=sessions)

    assert _kinds(recorded) == ["error finding"]
    assert recorded.notes[0].text.startswith("Making the events reported an error: no rule named: namespace(")
