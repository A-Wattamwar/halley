"""A session cassette's directory.

A cassette is a directory named by the id of its root session, in the sessions directory:

    <sessions directory>/<root session id>/
      raw/<session id>/grows/<name>   a file of the harness that only grows, as a log does
      raw/<session id>/rewritten/<name>/<number>-<sha256>
                                      each version of a file the harness rewrites
      blobs/sha256/                   files read from disk, stored by content

`raw/` holds the files a harness keeps for a session, byte for byte, under the name each has
in the session. The caller says which files there are. A file that only grows is copied once
and then added to: each time, the copy gains what the file has gained. If the file no longer
begins with what the copy holds, the copy is left as it is. A file the harness rewrites is
kept whole each time it is found changed: the versions are numbered from 1 in the order they
were seen, and each is named by its number and the SHA-256 of its content. A file that has
changed is read twice before it is kept, and is not kept if the two readings differ.

A file read from disk is stored once, under the SHA-256 of its content, at
`blobs/sha256/<first two hex digits>/<64 hex digits>`. That is where ATIF's archive layout
puts a blob. A blob is never replaced.

A recording holds everything typed or read in the session, so only the user who recorded may
read it: every directory made here has mode 700 and every file mode 600, whatever the umask
is. And a cassette inside a git work tree is refused unless git ignores it;
`refuse_work_tree` says which trees it sees.

`.lock`, in the cassette's directory, is an empty file. A writer holds a lock on it, so that
one writes at a time.

No harness is known here. Stdlib only. POSIX only, and on a file system that has hard links and
tells case apart. Where `Log` and `log` are one path, two sessions or two files whose names
differ only in case are taken for one, and nothing says so.
"""

import contextlib
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from time import sleep
from typing import Any, BinaryIO, Callable, Iterator, List, Optional, Set, Tuple

# One path component that is not hidden and cannot be taken for an option.
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_VERSION = re.compile(r"([0-9]{6,})-[0-9a-f]{64}")
_CHUNK = 1 << 20

# What adding one of the harness's files did.
COPIED = "copied"  # the cassette had no copy of the file, and has one now
GREW = "grew"  # the copy gained what the file had gained
NEW_VERSION = "new version"  # the file had changed, and is kept as its newest version
UNCHANGED = "unchanged"  # the cassette holds the file as it is
DIVERGED = "diverged"  # the file no longer begins with the copy, which is left as it was
UNSETTLED = "unsettled"  # the file was not the same at two readings, try after try; nothing was kept

# A file the harness rewrites is read twice before it is kept as a version, with a pause
# between the readings: how many times that is tried, and the pause in seconds.
_TRIES = 3
_PAUSE = 0.05


@dataclass(frozen=True)
class Added:
    """What adding one of the harness's files did, and how many bytes the cassette gained.

    `name` is the file's name as the cassette stores it: `runs/./1.jsonl` is `runs/1.jsonl`.
    """

    name: str
    outcome: str
    size: int


class CassetteError(Exception):
    """A cassette cannot be made or added to."""


class InsideWorkTree(CassetteError):
    """The cassette would be inside a git work tree that does not ignore it."""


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


def _file_name(value: str) -> PurePosixPath:
    """`value` as a path below a session's own directory.

    It is the name a file has in its session, such as `log.jsonl` or `runs/1.jsonl`. It comes
    from outside, so one that could lead out of the session's directory is refused.
    """
    path = PurePosixPath(value) if isinstance(value, str) and "\0" not in value else None
    if path is None or path.is_absolute() or not path.parts or ".." in path.parts:
        raise CassetteError(f"{value!r} cannot name a session's file here: a relative path with no '..' in it")
    return path


def _begins_with(file: BinaryIO, start: BinaryIO) -> bool:
    """Whether `file` begins with all of `start`. If it does, `file` is left just past it."""
    for chunk in iter(lambda: start.read(_CHUNK), b""):
        if file.read(len(chunk)) != chunk:
            return False
    return True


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


def _private_copy(source: BinaryIO, directory: Path) -> Tuple[Path, str, int]:
    """Copy the rest of `source` into a new file in `directory`, with mode 600.

    Returns the file, the SHA-256 of what it holds, and its size. The file's name begins with
    `.tmp-`: the caller links it under the name it is to have and removes this one. So a file
    is under its own name only once it is whole.
    """
    descriptor, name = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(descriptor, "wb") as copy:
            os.fchmod(copy.fileno(), 0o600)
            digest, size = hashlib.sha256(), 0
            for chunk in iter(lambda: source.read(_CHUNK), b""):
                digest.update(chunk)
                copy.write(chunk)
                size += len(chunk)
            copy.flush()
            os.fsync(copy.fileno())
    except BaseException:
        os.unlink(name)
        raise
    return Path(name), digest.hexdigest(), size


def _sha256_of(file: Path) -> str:
    """The SHA-256 of what `file` holds now."""
    digest = hashlib.sha256()
    with open(file, "rb") as source:
        for chunk in iter(lambda: source.read(_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _plain_files(top: Path) -> Iterator[Path]:
    """Each plain file under `top`, at any depth. A link is passed over, and so is what it leads to.

    That holds for `top` too, and for the directory it is in: if either is a link, there is no file.
    """
    if top.is_symlink() or top.parent.is_symlink():
        return
    for directory, _, names in os.walk(top):
        for name in names:
            path = Path(directory, name)
            if path.is_file() and not path.is_symlink():
                yield path


def _remove_tree(directory: Path) -> None:
    """Remove a directory of a writer's own, and all that is in it.

    `shutil.rmtree` goes through it. A link in it is removed and not followed. A file in it
    can be another name of a file the cassette keeps; that file stays. If a link, or
    anything else that is not a directory, stands where `directory` was, that is removed
    and is neither followed nor opened.

    A directory that its owner cannot read or write, however it came to be so, stops
    `rmtree`, at the directory or at something in it. The path it stopped at is tried once
    more, after the directory that path is in, and the path itself if it is a directory,
    have been given mode 700. Each is named by its path, after a look that it is a
    directory and not a link. Nothing above `directory` is given a mode. From Python 3.12.4
    `rmtree` reports a failure of that one more try on a file as a failure of the file's
    directory, which is then gone through once more, and the error that comes out names
    that directory.

    What mode 700 does not cure is not removed, and its error comes out. Nor are two trees.
    `rmtree` keeps a directory open for each level it is in, so one is a tree deeper than
    the process may have files open: `OSError`. The other is a tree that takes more calls,
    one inside another, than Python lets nest: `CassetteError`.
    Before Python 3.12.4 `rmtree` calls itself for each level. On any Python the one more
    try of a directory is a call inside the last, so a few hundred directories that their
    owner cannot use, each in the one before, are too many.
    """
    top = str(directory)
    tried: Set[str] = set()

    def once_more(function: Callable[..., Any], path: str, error: Any) -> None:
        # Up to Python 3.11 `error` is what `sys.exc_info()` gives; from 3.12 it is the error.
        error = error[1] if isinstance(error, tuple) else error
        if path in tried:
            raise error
        tried.add(path)
        for name in ([path] if path == top else [os.path.dirname(path), path]):
            if stat.S_ISDIR(os.lstat(name).st_mode):
                os.chmod(name, 0o700)
        if stat.S_ISDIR(os.lstat(path).st_mode):
            remove(path)
        else:
            os.unlink(path)

    def remove(path: str) -> None:
        if sys.version_info >= (3, 12):
            shutil.rmtree(path, onexc=once_more)
        else:
            shutil.rmtree(path, onerror=once_more)

    try:
        if stat.S_ISDIR(os.lstat(top).st_mode):
            remove(top)
        else:
            os.unlink(top)
    except RecursionError as error:
        raise CassetteError(
            f"{top} could not be removed: it took more calls, one inside another, than Python lets nest. "
            "Remove it by hand."
        ) from error


def _pause() -> None:
    """Wait between two readings of a file, for a harness that is writing it to get on."""
    sleep(_PAUSE)


def _git(
    *arguments: str, directory: Optional[Path] = None, configuration: bool = True
) -> Optional["subprocess.CompletedProcess[bytes]"]:
    """Run git, and give None when it cannot be run.

    With a `directory`, git runs there and without the variables that begin with `GIT_`: one
    such as `GIT_DIR` makes git answer for another repository than the one the directory is
    in. With no `directory`, git runs where the process stands, and those variables stay.

    The variables that begin with `GIT_CONFIG_` go by `configuration` and not by where git
    runs. They name or carry configuration from outside any repository, as `GIT_CONFIG_GLOBAL`
    and `GIT_CONFIG_COUNT` do. With `configuration` they stay, and git reads what the caller's
    own git reads. Without it they are left out, and git reads what a git reads that was not
    given them.

    Where nothing is left out, git gets the environment of the process as it is, which can
    hold a variable that `os.environ` does not show.

    What git prints is given as bytes. It can be a path, or quote the value of a variable,
    and neither has to be UTF-8.
    """
    command = ["git", *arguments] if directory is None else ["git", "-C", str(directory), *arguments]
    environment = None
    if directory is not None or not configuration:
        environment = {
            name: value
            for name, value in os.environ.items()
            if not name.startswith("GIT_") or (configuration if name.startswith("GIT_CONFIG_") else directory is None)
        }
    try:
        return subprocess.run(command, env=environment, capture_output=True, check=False)
    except OSError:
        return None


def refuse_work_tree(directory: Path) -> None:
    """Raise `InsideWorkTree` if `directory` is, or would be, in a git work tree that does not ignore it.

    Two work trees are looked for.

    One is the tree the directory itself is in: the directory, or one above it, holds a `.git`.
    Git is asked about it in the directory, and without the `GIT_*` variables of the
    environment, which could name another repository.

    The other is looked for when `GIT_DIR`, `GIT_WORK_TREE` or `GIT_COMMON_DIR` is set. It is
    the tree git works on where the process stands, with the environment as it is: the tree
    that `git add` would add to if it were run there. `GIT_COMMON_DIR` leaves the tree as it is
    and names another place for the repository's `info/exclude` and configuration, so git,
    run there, can ignore less than it does without the variable.

    In either tree the directory is allowed only if git says it ignores it, and git is asked
    twice: with the variables of the environment that begin with `GIT_CONFIG_`, which give it
    configuration, and without them. The first is what the caller's git reads. The second is
    what a git reads that is run later without them, as from another shell, or without a `-c`
    option. The second tree is asked for both ways too. Where git cannot be run, or cannot
    answer, a directory under a `.git` is refused. So the `GIT_CONFIG_` variables can add a
    refusal and cannot take one away. Nor can any other `GIT_` variable take away a refusal
    that comes from the tree the directory is in, since git is asked about that tree without
    them.

    A work tree that only a repository somewhere else names, by its `core.worktree` or by a
    `--work-tree` option, shows in neither way and is not refused.
    """
    directory = Path(directory).resolve()
    existing = next(path for path in (directory, *directory.parents) if path.is_dir())
    if any((path / ".git").exists() for path in (existing, *existing.parents)):
        _refuse_unless_ignored(directory, asked_in=existing)
    if any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
        tops = [_git("rev-parse", "--show-toplevel", configuration=configuration) for configuration in (True, False)]
        # Git ends the path with one newline. One before it is part of the tree's name.
        trees = {
            Path(os.fsdecode(top.stdout.removesuffix(b"\n"))).resolve()
            for top in tops
            if top is not None and top.returncode == 0
        }
        if any(tree == directory or tree in directory.parents for tree in trees):
            _refuse_unless_ignored(directory, asked_in=None)


def _refuse_unless_ignored(directory: Path, asked_in: Optional[Path]) -> None:
    """Raise `InsideWorkTree` unless git says it ignores `directory`, both times it is asked.

    It is asked with the `GIT_CONFIG_` variables of the environment, and then without them.
    `asked_in` is `_git`'s directory.
    """
    for configuration in (True, False):
        # The trailing slash tells git the path is a directory. Git cannot see that for itself
        # while the directory does not exist, and a pattern such as `sessions/` matches only one.
        ignored = _git(
            "check-ignore", "--quiet", "--", f"{directory}/", directory=asked_in, configuration=configuration
        )
        if ignored is not None and ignored.returncode == 0:
            continue
        where = ""
        if ignored is None:
            why = "git cannot be run to say whether it is ignored"
        elif ignored.returncode == 1 and configuration:
            why = "git does not ignore it"
        elif ignored.returncode == 1:
            why = (
                "git ignores it only with configuration given for this run, by a `git -c` option or a "
                "variable that begins with GIT_CONFIG_. A `git add` that is run without it would stage "
                "the cassette"
            )
            where = " by a rule in a .gitignore or in the repository's info/exclude"
        else:
            said = ignored.stderr.decode("utf-8", "replace").strip()
            why = f"git could not say whether it is ignored ({said or f'exit {ignored.returncode}'})"
        raise InsideWorkTree(
            f"{directory} is inside a git work tree, and {why}. A recording holds everything typed or "
            "read in the session. Name a directory outside the work tree with HALLEY_SESSIONS_DIR, or "
            f"have git ignore this one{where}."
        )


class Cassette:
    """The cassette of one root session, which may not exist yet. Making one touches nothing."""

    def __init__(self, sessions: Path, root_session_id: str):
        self.directory = Path(sessions) / _session_id(root_session_id)

    def blob(self, sha256: str) -> Path:
        """Where the blob with this SHA-256 is, or would be."""
        if not isinstance(sha256, str) or not _SHA256.fullmatch(sha256):
            raise CassetteError(f"{sha256!r} is not a SHA-256 as 64 lowercase hex digits")
        return self.directory / "blobs" / "sha256" / sha256[:2] / sha256

    def growing(self, session_id: str, name: str) -> Path:
        """Where the copy of a session's file that only grows is, or would be."""
        return self.directory / "raw" / _session_id(session_id) / "grows" / _file_name(name)

    def rewritten(self, session_id: str, name: str) -> Path:
        """The directory where the versions of a session's file that the harness rewrites are, or would be."""
        return self.directory / "raw" / _session_id(session_id) / "rewritten" / _file_name(name)

    def versions(self, session_id: str, name: str) -> List[Path]:
        """The versions kept of a session's file that the harness rewrites, oldest first."""
        directory = self.rewritten(session_id, name)
        if not directory.is_dir():
            return []
        numbered = [
            (_VERSION.fullmatch(path.name), path)
            for path in directory.iterdir()
            if path.is_file() and not path.is_symlink()
        ]
        return [path for _, path in sorted((int(match.group(1)), path) for match, path in numbered if match)]

    def sessions(self) -> List[str]:
        """The ids of the sessions the cassette holds files of, in the order of the ids."""
        raw = self.directory / "raw"
        if not raw.is_dir():
            return []
        return sorted(
            path.name for path in raw.iterdir() if _ID.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
        )

    def growing_names(self, session_id: str) -> List[str]:
        """The names of a session's files that only grow, each as `growing` takes it, in order."""
        top = self.directory / "raw" / _session_id(session_id) / "grows"
        return sorted(str(PurePosixPath(*path.relative_to(top).parts)) for path in _plain_files(top))

    def rewritten_names(self, session_id: str) -> List[str]:
        """The names of a session's files that the harness rewrites, each as `versions` takes it, in order.

        A file is listed once it has a version.
        """
        top = self.directory / "raw" / _session_id(session_id) / "rewritten"
        named = {path.parent for path in _plain_files(top) if _VERSION.fullmatch(path.name) and path.parent != top}
        return sorted(str(PurePosixPath(*directory.relative_to(top).parts)) for directory in named)

    @contextlib.contextmanager
    def writing(self) -> Iterator["Writer"]:
        """Make the cassette's directories if they are missing, and give the means to add to it.

        Raises `InsideWorkTree`, before it makes anything, if `refuse_work_tree` refuses the cassette.

        One writer at a time: a second call, from this process or another, waits until the
        first block has ended. A call made inside its own block would wait for ever.
        """
        refuse_work_tree(self.directory)
        _make_dir(self.directory / "raw")
        _make_dir(self.directory / "blobs" / "sha256")
        # The lock is on a file of the cassette's own, open for writing: a network file system
        # asks that of an exclusive lock. A link there is not followed. The system drops the
        # lock if the process dies.
        held = os.open(self.directory / ".lock", os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            os.fchmod(held, 0o600)
            fcntl.flock(held, fcntl.LOCK_EX)
            # A writer that was killed leaves the copy it was making, or the directory it was
            # working in. No other writer is at work now, so what is here belongs to none.
            for left in self.directory.glob(".tmp-*"):
                if left.is_dir() and not left.is_symlink():
                    _remove_tree(left)
                else:
                    left.unlink()
            yield Writer(self)
        finally:
            os.close(held)


class Writer:
    """Adds to a cassette. `Cassette.writing` makes one; nothing else should."""

    def __init__(self, cassette: Cassette):
        self.cassette = cassette

    def _keep(self, held: Path, kept: Path) -> None:
        """Give the whole file `held` the name `kept`, unless a file has that name already."""
        try:
            _make_dir(kept.parent)
            # A link, not a rename: a rename would replace a file that is there.
            try:
                os.link(held, kept)
            except FileExistsError:
                # A file of that name is the same content. Anything else there is in the way.
                if kept.is_symlink() or not kept.is_file():
                    raise
        finally:
            os.unlink(held)

    @contextlib.contextmanager
    def scratch(self) -> Iterator[Path]:
        """A directory of the writer's own to work in, with mode 700, removed when the block ends.

        It is in the cassette's directory, so a file made in it is on the cassette's file
        system: it can be given a name in the cassette whole, by a rename or a link. Its name
        begins with `.tmp-`. If the writer is killed, the next writer removes it. The same
        holds if it cannot be removed when the block ends, whatever the error: the block's
        own outcome stands, and the next writer removes the directory or says why it cannot.
        """
        directory = Path(tempfile.mkdtemp(dir=self.cassette.directory, prefix=".tmp-"))
        try:
            # mkdtemp takes the umask's bits away from the mode; this puts them back.
            os.chmod(directory, 0o700)
            yield directory
        finally:
            # A failure here must not take the place of what the block did or raised.
            with contextlib.suppress(Exception):
                _remove_tree(directory)

    def put_blob(self, source: BinaryIO) -> str:
        """Store the rest of `source` by its content, and return its SHA-256.

        Content the cassette already holds keeps the file it has.
        """
        held, sha256, _ = _private_copy(source, self.cassette.directory)
        self._keep(held, self.cassette.blob(sha256))
        return sha256

    def add_growing(self, session_id: str, name: str, source: Path) -> Added:
        """Bring the copy of a session's file that only grows up to date with `source`.

        The first time, the file is copied. After that the copy gains what the file has gained.
        If the file no longer begins with what the copy holds, because the harness cut or
        rewrote it, the copy is left as it is and the outcome is `DIVERGED`.

        The check and the copy are two steps. A file that the harness cuts and writes anew in
        place between the two is not seen, and the copy gains the end of the new file.
        """
        copy = self.cassette.growing(session_id, name)
        name = str(_file_name(name))
        with open(source, "rb") as theirs:
            _make_dir(copy.parent)
            created = not copy.exists()
            if not created:
                with open(copy, "rb") as ours:
                    if not _begins_with(theirs, ours):
                        return Added(name, DIVERGED, 0)
            flags = os.O_WRONLY | os.O_APPEND | (os.O_CREAT | os.O_EXCL if created else 0)
            with os.fdopen(os.open(copy, flags, 0o600), "ab") as ours:
                if created:
                    os.fchmod(ours.fileno(), 0o600)
                size = 0
                for chunk in iter(lambda: theirs.read(_CHUNK), b""):
                    ours.write(chunk)
                    size += len(chunk)
                ours.flush()
                os.fsync(ours.fileno())
        if created:
            return Added(name, COPIED, size)
        return Added(name, GREW if size else UNCHANGED, size)

    def add_rewritten(self, session_id: str, name: str, source: Path) -> Added:
        """Keep `source` as the newest version of a session's file that the harness rewrites.

        A file that is as its newest version has it adds nothing. Otherwise the file is kept
        whole as the next version, and the versions before it stay.

        A harness that writes a file in place can be part-way through, and what is read then
        is no version the harness wrote. So a file that has changed is read a second time,
        after a pause, and kept only if the two readings are the same. If they are not, that
        is tried again, `_TRIES` times in all. If no try gives two readings that are the same,
        nothing is kept and the outcome is `UNSETTLED`. A later run finds the file, once it
        holds still for the length of the pause.

        This makes it unlikely that a part-written file is kept. It does not rule it out. A
        file that stays part-written for longer than the pause, such as one cut to nothing and
        not yet written, is the same at both readings and is kept.
        """
        directory = self.cassette.rewritten(session_id, name)
        versions = self.cassette.versions(session_id, name)
        name = str(_file_name(name))
        for _ in range(_TRIES):
            with open(source, "rb") as theirs:
                held, sha256, size = _private_copy(theirs, self.cassette.directory)
            same = False
            try:
                if versions and versions[-1].name.endswith(f"-{sha256}"):
                    return Added(name, UNCHANGED, 0)
                _pause()
                same = _sha256_of(source) == sha256
            finally:
                if not same:
                    os.unlink(held)
            if same:
                break
        else:
            return Added(name, UNSETTLED, 0)
        number = int(versions[-1].name.split("-")[0]) + 1 if versions else 1
        self._keep(held, directory / f"{number:06d}-{sha256}")
        return Added(name, NEW_VERSION if versions else COPIED, size)
