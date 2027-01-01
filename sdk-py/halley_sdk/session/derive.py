"""Deriving a cassette's events file and its view from the files it keeps.

    <root session id>/
      session.atif-e.jsonl    derived: ATIF v2.0 events, in order
      session.atif.jsonl      derived: a view of the events, steps with their tool actions

The events file is made from `raw/` by an adapter of the `atif` package, the one for the
harness whose sessions the cassette holds. Each session the cassette keeps files of is staged
as its harness keeps it (`halley_sdk.session.stage`), and the adapter turns the staged
directory into events. The root session's events come first, then each other session's, in
the order of the session ids. The view is made from the events file by `atif`'s consolidation.

Both files are made whole, from everything kept, each time. They are written in a directory
of the writer's own and given their names in the cassette only once both are whole, so a
reader never finds a part of a file. If either cannot be made, the last two stay. The events
file is put in place first and the view straight after it, so for a moment a reader that
does not hold the cassette can find the new events beside the last view. A writer stopped
between the two, by a kill or by an error of the second rename, leaves them so until a
later run derives. Such an error comes out as the `OSError` it is.

`atif` reads an events file with limits of its own: by default 16 MiB a line and 512 MiB a
file. A cassette whose events pass one cannot be derived until the limit is raised.

An event made from a file the harness rewrites names the file and the version, by its number
and its digest. The staged directory holds only the newest version, under the file's own
name, so the adapter is told which version that is.

An entry of Halley's names an event by its trajectory's id and its own. Deriving anew must
not lose an event that an entry names, so the caller says which events are named, and if one
of them is not among the events `atif` reads from the new file, nothing is put in place.

The staged files are the cassette's own under other names, so an adapter that wrote to one
would change what is kept. Each staged file's size, modification time and mode are compared
before and after the adapter's call, and if one differs, or the file is gone, nothing is put
in place. A change that leaves the three as they were is not seen: a write of the same size
in the same tick of the file system's clock as the file's last write, or one after which the
adapter puts the time back. And a change is not undone. The kept file stays as the adapter
left it, so a later run, which compares that file with itself, does not see the change.

In one events file a trajectory's id is its own. So if the events of two sessions have a
trajectory id in common, nothing is put in place: `atif` would take the two for one.

What the adapter writes is copied line for line, and no line is changed. Two kinds of line
are left out: the opening line of each session's events after the first, since a file has
one, and a blank line. A later opening line is not compared with the first. A last line
without its end is given one.

No harness is known here. Needs the `atif` package with its `pydantic` extra, and so Python 3.12.
"""

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterable, Iterator, List, Optional, Tuple

import atif
from atif.adapters import ConvertOptions

from .cassette import Cassette, CassetteError, Writer, _make_dir
from .stage import stage

EVENTS = "session.atif-e.jsonl"
VIEW = "session.atif.jsonl"

# The key of `ConvertOptions.adapter_options` under which an adapter finds the versions staged:
# for each file of the session that the harness rewrites, by the file's name, the `number` and
# the `sha256` of the version it is given to read.
VERSIONS = "halley.versions"


class DeriveError(CassetteError):
    """The events file and the view could not be made. The ones the cassette has, if any, stay as they are."""


@dataclass(frozen=True)
class EventName:
    """How an entry of Halley's names an event: by the id of its trajectory and its own id.

    So an entry names an event of a trajectory. An event that changes only its session has
    no trajectory id in ATIF, and cannot be named.
    """

    trajectory_id: str
    event_id: str


class EventsGone(DeriveError):
    """Events that entries of Halley's name are not among the events derived. `names` has each once."""

    def __init__(self, names: Iterable[EventName]):
        self.names = tuple(names)
        listed = ", ".join(f"{name.event_id!r} of trajectory {name.trajectory_id!r}" for name in self.names)
        super().__init__(
            f"Halley's entries name {len(self.names)} event(s) that the events derived do not hold: {listed}. "
            "The events file and the view were left as they were."
        )


@dataclass(frozen=True)
class Derived:
    """What deriving made: the events file, the view, and what was reported while making them.

    `findings` are `atif` findings: the adapter's, then those of reading the events and of
    consolidating them. None of them stopped the files from being made. `steps` is how many
    steps the view holds, over all its trajectories.
    """

    events: Path
    view: Path
    findings: Tuple[Any, ...]
    steps: int


def derive(writer: Writer, adapter: Any, named: Iterable[EventName] = ()) -> Derived:
    """Make the cassette's events file and its view anew from the files it keeps, and put them in place.

    `adapter` is an `atif` adapter that reads a directory: it has
    `import_path(source, destination, *, options)`. It is called once for each session, with
    the staged directory, a file to write the session's events to, and the session's id in
    `options.session_id`. The staged directory is named by the session's id. Its files are
    the cassette's own under other names, so the adapter must not write to them. Which
    version of each rewritten file is staged is in `options.adapter_options[VERSIONS]`.

    `named` are the events that Halley's entries name. The caller reads them from the
    entries, and reads a correction in place of the entry it corrects.

    Raises `DeriveError` if the cassette holds no session's files, if the adapter fails, if
    what it wrote is not an ATIF events file, if it changed a file it was given, if two
    sessions' events have a trajectory id in common, or if `atif` cannot make the view.
    Raises `EventsGone`, which is a `DeriveError`, if an event that is `named` is not among
    the events `atif` reads from the new file. The events file and the view the cassette had
    then stay.
    """
    cassette = writer.cassette
    root = cassette.directory.name
    sessions = sorted(cassette.sessions(), key=lambda session_id: (session_id != root, session_id))
    if not sessions:
        raise DeriveError(f"{cassette.directory} holds no session's files, so there is nothing to derive from")
    findings: List[Any] = []
    owners: Dict[str, str] = {}
    with writer.scratch() as work:
        events = work / EVENTS
        with _private(events) as merged:
            for session_id in sessions:
                converted = _convert(adapter, cassette, session_id, work, findings)
                _copy_records(converted, merged, session_id, owners, with_opening=session_id == sessions[0])
        view = work / VIEW
        try:
            read: List[Any] = []
            document = atif.load(events, on_finding=read.append)
            findings.extend(read)
            # Every line of the events file is whole. So when `atif` says it dropped the last
            # one as cut short, it could not read a line that the file holds.
            if any(finding.rule_id == "reader-truncated-tail" for finding in read):
                raise DeriveError("`atif` could not read the last line of the events, so the view would lack it")
            # The events held are the ones `atif` read, not the ones the lines seem to hold.
            held = {
                EventName(record.trajectory_id, record.event.event_id)
                for record in document.events
                if record.trajectory_id is not None
            }
            gone = [name for name in dict.fromkeys(named) if name not in held]
            if gone:
                raise EventsGone(gone)
            consolidated = atif.consolidate(document, on_finding=findings.append)
            steps = sum(len(trajectory.steps) for trajectory in consolidated.trajectories)
            with _private(view) as file:
                atif.dump(consolidated, file)
        except atif.AtifError as error:
            raise DeriveError(f"the view could not be made from the events: {error}") from error
        os.replace(events, cassette.directory / EVENTS)
        os.replace(view, cassette.directory / VIEW)
    return Derived(cassette.directory / EVENTS, cassette.directory / VIEW, tuple(findings), steps)


def _convert(adapter: Any, cassette: Cassette, session_id: str, work: Path, findings: List[Any]) -> Path:
    """Have the adapter turn one session's files into events, in a file of `work`. Returns the file."""
    staged = work / "staged" / session_id
    converted = work / "converted" / f"{session_id}.atif-e.jsonl"
    versions = stage(cassette, session_id, staged)
    _make_dir(converted.parent)
    options = ConvertOptions(session_id=session_id, adapter_options={VERSIONS: versions})
    given = {name: _facts(staged / name) for name in _names(staged)}
    try:
        result = adapter.import_path(staged, converted, options=options)
    except Exception as error:
        raise DeriveError(f"the adapter could not turn session {session_id} into events: {error}") from error
    changed = sorted(name for name, facts in given.items() if _facts(staged / name) != facts)
    if changed:
        raise DeriveError(
            f"the adapter changed {len(changed)} file(s) of session {session_id} that it was given to read: "
            f"{', '.join(changed)}. A staged file is the kept file under another name, so compare what the "
            "cassette keeps of the session with the harness's own files."
        )
    if not converted.is_file():
        raise DeriveError(f"the adapter wrote no events for session {session_id}")
    # The adapter made the file by its own means, so with the umask's mode.
    os.chmod(converted, 0o600)
    findings.extend(getattr(result, "findings", ()))
    return converted


def _names(directory: Path) -> List[str]:
    """The name, in `directory`, of each file under it."""
    return [
        os.path.relpath(os.path.join(parent, name), directory)
        for parent, _, names in os.walk(directory)
        for name in names
    ]


def _facts(file: Path) -> Optional[Tuple[int, int, int]]:
    """A file's size, modification time and mode, or None if it is not there. A link is not followed."""
    try:
        status = os.lstat(file)
    except OSError:
        return None
    return status.st_size, status.st_mtime_ns, status.st_mode


def _copy_records(
    converted: Path, merged: BinaryIO, session_id: str, owners: Dict[str, str], with_opening: bool
) -> None:
    """Add the records the adapter wrote for one session to the events file, line for line.

    The opening line, which says the file holds ATIF events, is copied only `with_opening`.
    `owners` has, for each trajectory id met so far, the session whose events hold it.
    """
    with open(converted, "rb") as theirs:
        opening = theirs.readline()
        if not _opens_events(opening):
            raise DeriveError(f"what the adapter wrote for session {session_id} does not open as an ATIF events file")
        if with_opening:
            merged.write(_whole(opening))
        for line in theirs:
            if line.strip():
                record = _record(line, session_id)
                trajectory_id = record.get("trajectory_id") if record.get("type") == "event" else None
                if isinstance(trajectory_id, str) and owners.setdefault(trajectory_id, session_id) != session_id:
                    raise DeriveError(
                        f"the events of sessions {owners[trajectory_id]} and {session_id} both have a trajectory "
                        f"with the id {trajectory_id!r}, and in one events file a trajectory's id is its own"
                    )
                merged.write(_whole(line))


def _opens_events(line: bytes) -> bool:
    """Whether `line` is the opening line of an ATIF events file."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return False
    meta = record.get("meta") if isinstance(record, dict) and record.get("type") == "meta" else None
    return isinstance(meta, dict) and meta.get("document_type") == "events"


def _record(line: bytes, session_id: str) -> Dict[str, Any]:
    """The record a line of an adapter's events holds."""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        record = None
    if not isinstance(record, dict):
        raise DeriveError(f"what the adapter wrote for session {session_id} has a line that is not a record")
    return record


def _whole(line: bytes) -> bytes:
    """`line`, ended as a line is. An adapter may leave its last line without the end."""
    return line if line.endswith(b"\n") else line + b"\n"


@contextlib.contextmanager
def _private(path: Path) -> Iterator[BinaryIO]:
    """A new file at `path` with mode 600, open for writing. It is on the disk when the block ends."""
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as file:
        os.fchmod(file.fileno(), 0o600)
        yield file
        file.flush()
        os.fsync(file.fileno())
