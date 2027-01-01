"""`record`: bring a session of a harness into its cassette.

`record(harness, session_id)` asks the harness's plugin which files the session has, adds
each to the session's cassette as its kind is added, and makes the events file and the view
anew. Run again, it adds what the files have gained. The cassette is named by the session's
id, in the sessions directory.

The order is: the session's id and the sessions directory are checked; the plugin is found
and asked for the session's files and for its adapter; the cassette is taken for writing;
what the plugin gave is checked against what the cassette keeps; each file is added, those
that only grow first and then those the harness rewrites, each kind in the order of the
names; the events file and the view are derived from everything kept. Nothing is made
before the plugin has answered.

Every file is tried. One that cannot be added does not stop the others: a file the harness
rewrites is kept only as it is when `record` runs, so a run that stopped at the first
failure would lose the versions of every file after it.

What `record` gives back says what was done with each file, and has notes for the person
who recorded. A note has a kind and a sentence, and is for something that did not stop the
run:

- `NOT_ADDED`: a file could not be added, or not all of it. It is not there, is not a
  regular file, has a name too long to keep and stage in the cassette, or could not be read
  or written. Where the reading of a file that only grows fails part-way, the cassette's
  copy has gained what was read before it failed, which is a beginning of the file.
- `DIVERGED`: a file that only grows no longer begins with the cassette's copy, which was
  left as it was.
- `UNSETTLED`: a file the harness rewrites did not hold still, and was left for a later run.
- `GONE`: the cassette keeps a file of the session that the plugin no longer gives.
- `FINDING`: the adapter, or `atif`, reported a finding it calls an error.
- `NO_STEP`: the view holds no step.
- `LEFT`: a directory the run worked in could not be removed. The next writer removes it,
  or says why it cannot.

What stops the run is raised:

- `PluginError`: no plugin, or one that fails, or an answer that cannot be used. `NoSession`
  is the one for a session the harness does not have.
- `RecordError`: the sessions directory is not an absolute path or cannot be found, or the
  cassette's path cannot be resolved; the plugin gave no files; a name or a path it gave
  cannot be handed to the system; a file's kind changed; a name given and a name kept
  cannot both be files in one directory; the cassette could not be written; or the events
  could not be derived in a run that had notes. The error then carries the notes, in its
  text and as `notes`, and the `DeriveError` or other error of the cassette is its cause.
- `CassetteBusy`: another writer held the cassette for the whole wait.
- `InsideWorkTree`, `DeriveError`, and any other `CassetteError` of the cassette's own.

When a run is stopped, the files it had added stay, since a cassette is only added to, and
the events file and the view are the ones from before, with one exception that is
`derive`'s: it puts the events file in place and then the view, and a run stopped between
the two leaves the new events beside the old view until a later run derives.

What is not caught: an adapter or a plugin that does not keep to what is asked of it can
raise something that is none of these, as an adapter whose findings are not a sequence
does. That comes out as it is. So does what git prints that is not UTF-8, which the check
for a work tree raises as `UnicodeDecodeError`.

Every run derives, from everything kept, whether or not a file gained anything.

Not here yet: file snapshots, a session that is a fork of another, and the events that
Halley's entries name, of which there are none until a savepoint can be made. Nothing the
cassette keeps says which harness it is of.

No harness is known here. Needs the `atif` package, as deriving does, and so Python 3.12.
"""

import os
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Dict, List, Optional, Set, Tuple

from atif.findings import Severity

from . import plugin
from .cassette import DIVERGED, UNSETTLED, Added, Cassette, CassetteError, sessions_dir
from .derive import Derived, derive
from .plugin import SessionFiles

# How long `record` waits for a cassette that another writer holds, in seconds.
WAIT = 60.0

# What a file that could not be added has as its outcome, and the kinds of note beside
# `DIVERGED` and `UNSETTLED`.
NOT_ADDED = "not added"
GONE = "no longer given"
FINDING = "error finding"
NO_STEP = "no step"
LEFT = "left behind"

# How much longer than a file's name the longest path made for it in a cassette is, past the
# cassette's directory and the session's id: the path of a version of a rewritten file, and
# the path it is staged at, with room to spare.
_ROOM = 128


class RecordError(CassetteError):
    """The session could not be recorded. `notes` has what the run had noted before it stopped."""

    def __init__(self, message: str, notes: Tuple["Note", ...] = ()):
        super().__init__(message)
        self.notes = tuple(notes)


@dataclass(frozen=True)
class Note:
    """Something the person who recorded should know, which did not stop the run.

    `kind` is one of `NOT_ADDED`, `DIVERGED`, `UNSETTLED`, `GONE`, `FINDING`, `NO_STEP` and
    `LEFT`. `text` is a sentence.
    """

    kind: str
    text: str


@dataclass(frozen=True)
class Recorded:
    """What a run of `record` did.

    `added` has one entry for each file the plugin gave: the files that only grow, then the
    files the harness rewrites, each kind in the order of the names. The outcome of a file
    that could not be added, or not in full, is `NOT_ADDED`, with a size of 0 whatever a
    copy gained.
    """

    cassette: Path
    added: Tuple[Added, ...]
    derived: Derived
    notes: Tuple[Note, ...]


def record(harness: str, session_id: str, *, sessions: Optional[Path] = None, wait: Optional[float] = WAIT) -> Recorded:
    """Bring the session `session_id` of `harness` into its cassette, and derive its events and view.

    `sessions` is the directory cassettes are kept in, `sessions_dir()` if not given. `wait`
    is how many seconds to wait for a cassette that another writer holds; with `None` the
    wait has no end.

    Raises `PluginError`, or a `CassetteError` such as `RecordError`: see the top of this file.
    """
    held = Cassette(_sessions(sessions), session_id)
    try:
        held.directory.resolve()
    except (OSError, RuntimeError) as error:
        # Up to Python 3.12 a loop of links is a `RuntimeError` here.
        raise RecordError(f"{held.directory} cannot be a cassette's directory: {error}") from error
    found = plugin.find(harness)
    files = found.session_files(session_id)
    adapter = found.adapter()
    if not files.growing and not files.rewritten:
        raise RecordError(
            f"the plugin for {harness!r} gave no files for session {session_id!r}, so there is nothing to record"
        )
    _refuse_what_cannot_be_a_path(harness, files)
    added: List[Added] = []
    notes: List[Note] = []
    try:
        with held.writing(wait=wait) as writer:
            notes += _against_what_is_kept(held, session_id, files)
            for add, given in ((writer.add_growing, files.growing), (writer.add_rewritten, files.rewritten)):
                for name, source in sorted(given.items()):
                    why = _why_not(held, session_id, name, source)
                    if why is None:
                        try:
                            added.append(add(session_id, name, source))
                            continue
                        except OSError as error:
                            why = f"could not be added, or not all of it: {error}"
                    added.append(Added(name, NOT_ADDED, 0))
                    notes.append(Note(NOT_ADDED, f"The file {name!r}, at {source}, {why}."))
            for outcome, said in (
                (DIVERGED, "no longer begins with the copy the cassette has, which was left as it was. Nothing was added to it"),
                (UNSETTLED, "did not hold still while it was read, and was left for a later run"),
            ):
                notes += [Note(outcome, f"The file {one.name!r} {said}.") for one in added if one.outcome == outcome]
            try:
                derived = derive(writer, adapter)
            except CassetteError as error:
                if not notes:
                    raise
                # The notes may say why: a first run in which no file could be added has nothing to derive from.
                raise _with_notes(str(error), notes) from error
            # Looked for while the cassette is still held: after that, such a directory can
            # be another writer's, at work.
            left = sorted(path.name for path in held.directory.glob(".tmp-*"))
    except OSError as error:
        raise _with_notes(f"{held.directory} could not be written: {error}", notes) from error
    for finding in derived.findings:
        if getattr(finding, "severity", None) == Severity.ERROR:
            rule = getattr(finding, "rule_id", None) or "no rule named"
            message = getattr(finding, "message", None) or repr(finding)
            notes.append(Note(FINDING, f"Making the events reported an error: {rule}: {message}"))
    if not derived.steps:
        notes.append(
            Note(NO_STEP, "The view holds no step: the adapter made no event with a step from the session's files.")
        )
    if left:
        notes.append(
            Note(
                LEFT,
                f"What the run worked in could not be removed from {held.directory}: {', '.join(left)}. "
                "The next writer removes it, or says why it cannot.",
            )
        )
    return Recorded(held.directory, tuple(added), derived, tuple(notes))


def _with_notes(message: str, notes: List[Note]) -> RecordError:
    """A `RecordError` for a run that stopped, with what it had noted before it did."""
    if notes:
        message = message if message.endswith((".", "!", "?")) else message + "."
        message = f"{message} Before that, the run noted: {' '.join(note.text for note in notes)}"
    return RecordError(message, tuple(notes))


def _sessions(sessions: Optional[Path]) -> Path:
    """The directory cassettes are kept in: the one given, if it can be one, or `sessions_dir()`."""
    if sessions is None:
        try:
            return sessions_dir()
        except RuntimeError as error:
            # `Path.home()` says so where there is no home directory to be found.
            raise RecordError(f"the sessions directory cannot be found: {error} Name one with HALLEY_SESSIONS_DIR.") from error
    try:
        given = os.fspath(sessions)
        usable = isinstance(given, str) and os.path.isabs(given) and "\0" not in given
        os.fsencode(given)
    except (TypeError, UnicodeError):
        usable = False
    if not usable:
        raise RecordError(f"the sessions directory given is {sessions!r}, which is not an absolute path")
    return Path(given)


def _refuse_what_cannot_be_a_path(harness: str, files: SessionFiles) -> None:
    """Raise unless each name and each path the plugin gave can be handed to the system as a path.

    A `str` can hold a surrogate that stands for no byte of a path. Opening such a path
    raises `UnicodeEncodeError`, which is no `OSError`, so it is looked for here.
    """
    for given in (files.growing, files.rewritten):
        for name, source in given.items():
            for what, value in (("name", name), ("path", str(source))):
                try:
                    os.fsencode(value)
                except UnicodeError:
                    raise RecordError(
                        f"the plugin for {harness!r} gave a file of a session the {what} {value!r}, which "
                        "cannot be the path of a file on this system"
                    ) from None


def _why_not(held: Cassette, session_id: str, name: str, source: Path) -> Optional[str]:
    """What to say of a file that is not to be added, as far as can be seen before it is opened, or None.

    What is not a regular file is not opened: a fifo with no writer would hold the run, and
    the cassette with it, for as long as it stayed so. The look and the opening are two
    steps, so a file that becomes one between them is not seen.

    A name is kept only if every path the cassette makes for it fits. The path a file is
    staged at for the adapter is longer than the path it is kept at, so a name that could
    just be kept would stop every later run as it was staged.
    """
    try:
        if not stat.S_ISREG(os.stat(source).st_mode):
            return "was not added: it is not a regular file"
    except OSError as error:
        return f"was not added: {error}"
    try:
        longest = os.pathconf(held.directory, "PC_PATH_MAX")
    except (OSError, ValueError):
        longest = 4096
    used = sum(len(os.fsencode(part)) for part in (str(held.directory), session_id, name)) + _ROOM
    if used > longest:
        return f"was not added: its name is too long to keep and to stage under {held.directory}"
    return None


def _against_what_is_kept(held: Cassette, session_id: str, files: SessionFiles) -> List[Note]:
    """Check the names the plugin gave against the names the cassette keeps for the session.

    Raises `RecordError` if a file kept as one kind is now given as the other, or if a name
    given and a name kept cannot both be files in one directory. Gives a note for each kept
    file that is no longer given.
    """
    kept: Dict[str, Set[PurePosixPath]] = {
        "growing": {PurePosixPath(name) for name in held.growing_names(session_id)},
        "rewritten": {PurePosixPath(name) for name in held.rewritten_names(session_id)},
    }
    given: Dict[str, Set[PurePosixPath]] = {
        "growing": {PurePosixPath(name) for name in files.growing},
        "rewritten": {PurePosixPath(name) for name in files.rewritten},
    }
    called = {"growing": "one that only grows", "rewritten": "one the harness rewrites"}
    for was, now in (("growing", "rewritten"), ("rewritten", "growing")):
        changed = sorted(kept[was] & given[now])
        if changed:
            raise RecordError(
                f"{held.directory} keeps the file {str(changed[0])!r} of session {session_id!r} as "
                f"{called[was]}, and the plugin now gives it as {called[now]}. Nothing was added."
            )
    every_kept = kept["growing"] | kept["rewritten"]
    every_given = given["growing"] | given["rewritten"]
    # Two names the plugin gave together were checked as it answered, and every name kept
    # was once given and passed this check. So a pair found here has one name of each.
    names = every_kept | every_given
    for name in sorted(names):
        above = sorted(parent for parent in name.parents if parent in names)
        if above:
            raise RecordError(
                f"session {session_id!r} has the files {str(above[0])!r} and {str(name)!r}, one kept in "
                f"{held.directory} and one now given by the plugin, and the first is where the "
                "directory of the second would be. Nothing was added."
            )
    return [
        Note(GONE, f"The cassette keeps the file {str(name)!r}, which the plugin no longer gives for the session. Its copy stays.")
        for name in sorted(every_kept - every_given)
    ]
