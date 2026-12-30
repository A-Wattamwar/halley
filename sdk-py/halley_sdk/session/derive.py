"""Deriving a cassette's events file from the files it keeps.

    <root session id>/
      session.atif-e.jsonl    derived: ATIF v2.0 events, in order

The events file is made from `raw/` by an adapter of the `atif` package, the one for the
harness whose sessions the cassette holds. Each session the cassette keeps files of is staged
as its harness keeps it (`halley_sdk.session.stage`), and the adapter turns the staged
directory into events. The root session's events come first, then each other session's, in
the order of the session ids.

The file is made whole, from everything kept, each time. It is written in a directory of the
writer's own and given its name in the cassette only once it is whole, so a reader finds the
last file or the new one and never a part of one. If it cannot be made, the last one stays.

What the adapter writes is copied line for line, and no line is changed. Two kinds of line
are left out: the opening line of each session's events after the first, since a file has
one, and a blank line. A later opening line is not compared with the first. A last line
without its end is given one.

No harness is known here. Needs the `atif` package, and so Python 3.12.
"""

import contextlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Dict, Iterator, List, Tuple

from atif.adapters import ConvertOptions

from .cassette import Cassette, CassetteError, Writer, _make_dir
from .stage import stage

EVENTS = "session.atif-e.jsonl"


class DeriveError(CassetteError):
    """The events file could not be made. The one the cassette has, if any, stays as it is."""


@dataclass(frozen=True)
class Derived:
    """What deriving made: the events file, and what the adapter reported while making it.

    `findings` are `atif` findings. None of them stopped the file from being made.
    """

    events: Path
    findings: Tuple[Any, ...]


def derive(writer: Writer, adapter: Any) -> Derived:
    """Make the cassette's events file anew from the files it keeps, and put it in place.

    `adapter` is an `atif` adapter that reads a directory: it has
    `import_path(source, destination, *, options)`. It is called once for each session, with
    the staged directory, a file to write the session's events to, and the session's id in
    `options.session_id`. The staged directory is named by the session's id. Its files are
    the cassette's own under other names, so the adapter must not write to them.

    Raises `DeriveError` if the cassette holds no session's files, if the adapter fails, or
    if what it wrote is not an ATIF events file. The events file the cassette had then stays.
    """
    cassette = writer.cassette
    root = cassette.directory.name
    sessions = sorted(cassette.sessions(), key=lambda session_id: (session_id != root, session_id))
    if not sessions:
        raise DeriveError(f"{cassette.directory} holds no session's files, so there is nothing to derive from")
    findings: List[Any] = []
    with writer.scratch() as work:
        events = work / EVENTS
        with _private(events) as merged:
            for session_id in sessions:
                converted = _convert(adapter, cassette, session_id, work, findings)
                _copy_records(converted, merged, session_id, with_opening=session_id == sessions[0])
        os.replace(events, cassette.directory / EVENTS)
    return Derived(cassette.directory / EVENTS, tuple(findings))


def _convert(adapter: Any, cassette: Cassette, session_id: str, work: Path, findings: List[Any]) -> Path:
    """Have the adapter turn one session's files into events, in a file of `work`. Returns the file."""
    staged = work / "staged" / session_id
    converted = work / "converted" / f"{session_id}.atif-e.jsonl"
    stage(cassette, session_id, staged)
    _make_dir(converted.parent)
    try:
        result = adapter.import_path(staged, converted, options=ConvertOptions(session_id=session_id))
    except Exception as error:
        raise DeriveError(f"the adapter could not turn session {session_id} into events: {error}") from error
    if not converted.is_file():
        raise DeriveError(f"the adapter wrote no events for session {session_id}")
    # The adapter made the file by its own means, so with the umask's mode.
    os.chmod(converted, 0o600)
    findings.extend(getattr(result, "findings", ()))
    return converted


def _copy_records(converted: Path, merged: BinaryIO, session_id: str, with_opening: bool) -> None:
    """Add the records the adapter wrote for one session to the events file, line for line.

    The opening line, which says the file holds ATIF events, is copied only `with_opening`.
    """
    with open(converted, "rb") as theirs:
        opening = theirs.readline()
        if not _opens_events(opening):
            raise DeriveError(f"what the adapter wrote for session {session_id} does not open as an ATIF events file")
        if with_opening:
            merged.write(_whole(opening))
        for line in theirs:
            if line.strip():
                _record(line, session_id)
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
