"""A session's files, laid out as the harness keeps them.

The cassette keeps the files of a session under `raw/`: a file that only grows as one copy,
and a file the harness rewrites version by version. An adapter reads a directory shaped like
its harness's own. `stage` makes that directory: each file under the name it has in its
session, and a file the harness rewrites as its newest version.

The staged files are hard links to the files the cassette keeps, so staging copies nothing
however long a log is. A staged file is therefore the kept file under another name: whoever
is given the directory may read it and must not write to it. Giving a kept file another name,
and taking the name away again, moves the file's change time and nothing else of it.

No harness is known here. Stdlib only.
"""

import os
from pathlib import Path
from typing import Dict

from .cassette import Cassette, CassetteError, _make_dir


class StageError(CassetteError):
    """A session's files cannot be laid out as its harness keeps them."""


def stage(cassette: Cassette, session_id: str, directory: Path) -> Dict[str, Dict[str, object]]:
    """Make `directory`, and in it each file the cassette keeps of a session, under its own name.

    `directory` must not exist yet, and has to be on the cassette's file system. It and every
    directory made in it have mode 700.

    Returns, for each file the harness rewrites, which version was staged: its `number` and
    its `sha256`, by the file's name.

    Call it while the cassette is held for writing. A file that only grows is added to in
    place, so a reader of the staged directory would see it change under a writer.
    """
    directory = Path(directory)
    if directory.exists() or directory.is_symlink():
        raise StageError(f"{directory} is there already")
    _make_dir(directory)
    for name in cassette.growing_names(session_id):
        _link(cassette.growing(session_id, name), directory, name)
    staged: Dict[str, Dict[str, object]] = {}
    for name in cassette.rewritten_names(session_id):
        newest = cassette.versions(session_id, name)[-1]
        number, sha256 = newest.name.split("-")
        _link(newest, directory, name)
        staged[name] = {"number": int(number), "sha256": sha256}
    return staged


def _link(kept: Path, directory: Path, name: str) -> None:
    """Give the kept file the name `name` in `directory`."""
    staged = directory / name
    try:
        _make_dir(staged.parent)
        os.link(kept, staged)
    except FileExistsError as error:
        raise StageError(
            f"two of the session's files have names that cannot both be in one directory: {name!r} and another"
        ) from error
