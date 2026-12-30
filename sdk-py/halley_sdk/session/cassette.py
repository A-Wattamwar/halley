"""A session cassette's directory.

A cassette is a directory named by the id of its root session, in the sessions directory:

    <sessions directory>/<root session id>/
      raw/              the harness's own files of each session
      blobs/sha256/     files read from disk, stored by content

A recording holds everything typed or read in the session, so only the user who recorded may
read it: every directory made here has mode 700, whatever the umask is.

No harness is known here. Stdlib only, POSIX only.
"""

import contextlib
import os
import re
from pathlib import Path
from typing import Iterator

# One path component that is not hidden and cannot be taken for an option.
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class CassetteError(Exception):
    """A cassette cannot be made or added to."""


def sessions_dir() -> Path:
    """Where cassettes are kept: the directory `HALLEY_SESSIONS_DIR` names, or `~/.halley/sessions`.

    The variable has to hold an absolute path. A `~` in it is not expanded, and a relative path
    would be another directory wherever a session is run.
    """
    named = os.environ.get("HALLEY_SESSIONS_DIR")
    if not named:
        return Path.home() / ".halley" / "sessions"
    if not os.path.isabs(named):
        raise CassetteError(f"HALLEY_SESSIONS_DIR is {named!r}, which is not an absolute path")
    return Path(named)


def _session_id(value: str) -> str:
    """`value`, if it can name a directory of its own.

    A session id comes from a harness's files. It is refused unless it is one plain path
    component, so it cannot lead out of the directory it is joined to.
    """
    if not isinstance(value, str) or not _ID.fullmatch(value):
        raise CassetteError(
            f"{value!r} cannot be a session id here: 1 to 128 letters, digits, '.', '_' or '-', "
            "starting with a letter or digit"
        )
    return value


def _make_dir(directory: Path) -> None:
    """Make `directory` and each parent it lacks, with mode 700. One that exists is left as it is."""
    missing = []
    while not directory.is_dir():
        missing.append(directory)
        directory = directory.parent
    for path in reversed(missing):
        try:
            os.mkdir(path, 0o700)
        except FileExistsError:
            if not path.is_dir():
                raise
            continue  # another process made it first
        # mkdir takes the umask's bits away from the mode; this puts them back.
        os.chmod(path, 0o700)


class Cassette:
    """The cassette of one root session, which may not exist yet. Making one touches nothing."""

    def __init__(self, sessions: Path, root_session_id: str):
        self.directory = Path(sessions) / _session_id(root_session_id)

    @contextlib.contextmanager
    def writing(self) -> Iterator["Writer"]:
        """Make the cassette's directories if they are missing, and give the means to add to it."""
        _make_dir(self.directory / "raw")
        _make_dir(self.directory / "blobs" / "sha256")
        yield Writer(self)


class Writer:
    """Adds to a cassette. `Cassette.writing` makes one; nothing else should."""

    def __init__(self, cassette: Cassette):
        self.cassette = cassette
