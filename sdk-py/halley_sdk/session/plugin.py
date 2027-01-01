"""How the plugin for a harness is found, and what it is asked.

The session commands are the same for every harness. What differs by harness lives in a
plugin: a Python package installed beside Halley. A plugin says which harness it is for by
an entry point in the group `halley.session_plugins`, named for the harness:

    [project.entry-points."halley.session_plugins"]
    some-harness = "some_package:SomePlugin"

The harness's name is matched as it is written: `Some-Harness` is not `some-harness`. The
entry point names a class, or a function, that is called with no arguments and gives the
plugin. A plugin has two methods here; the session commands that come later ask for more.

    session_files(session_id)   the files the harness keeps for the session, as they are now.
                                It gives an object with two attributes, `growing` and
                                `rewritten`, each a mapping: for each file, by the name it
                                has in its session, the absolute path it is at. `growing`
                                has the files that only grow, as a log does, and
                                `rewritten` the files the harness rewrites. `SessionFiles`
                                is such an object. A name is a `str`: a relative path
                                with `/` between its parts and no `..`, such as
                                `runs/1.jsonl`. If the harness has no such session, it
                                gives `None`.
    adapter()                   an `atif` adapter that turns the session's files into ATIF
                                events. It has `import_path(source, destination, *,
                                options)`, the call by which an `atif` adapter reads a path.

A plugin needs nothing of Halley's to give these, so it does not have to import Halley.
An `Exception` a plugin raises as it is loaded, as it is asked, or as its answer is read comes
out as a `PluginError`. What is not one, such as `SystemExit`, goes through.

The files a plugin gives are checked here, where they come in. A name has to be such a
relative path, and a path absolute. And a session's files are laid out for the adapter in
one directory, each under its own name, so no two of them may have one name, and none may
have a name that another has as a directory above it. That holds across the two kinds.

Names are compared as they are written. Two that differ only in case, or only in the Unicode
form of a letter, as `é` in one code point and in two, are two names here and are not
refused. On a file system that takes such a pair for one path they are one file in the
cassette, which is a limit of the cassette and is for `record` to say.

No harness is known here. Stdlib only.
"""

import os
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Mapping, Tuple, Union

from .cassette import CassetteError, _file_name

GROUP = "halley.session_plugins"

# What `getattr` gives for an attribute that is not there.
_ABSENT = object()


class PluginError(Exception):
    """The plugin for a harness cannot be found, or cannot be used."""


class NoSession(PluginError):
    """The harness has no session of the id asked for."""


@dataclass(frozen=True)
class SessionFiles:
    """The files a harness keeps for one session: where each is now, by the name it has in the session."""

    growing: Mapping[str, Path]
    rewritten: Mapping[str, Path]


def _entry_points() -> List[Tuple[str, str, str]]:
    """Each plugin entry point installed: the harness, what it names, and the package it is of.

    Raises `PluginError` if the entry points of the installed packages cannot be read. One
    package whose entry points are not written as they should be can stop the read for all,
    and which packages do is for Python to say: up to 3.14 a value such as `some tool:main`
    is read, and 3.15 refuses it. The refusal names the packages.
    """
    found = []
    try:
        for entry in metadata.entry_points(group=GROUP):
            try:
                package = entry.dist.name
            except Exception:
                # The package's metadata is missing, or gives no name.
                package = None
            found.append((entry.name, entry.value, package or "an unnamed package"))
    except Exception as error:
        raise PluginError(
            f"the entry points of the packages installed in this Python could not be read: {error!r}.{_unreadable()}"
        ) from error
    return found


def _unreadable() -> str:
    """A sentence that names the installed packages whose entry points cannot be read, or nothing."""
    packages = set()
    try:
        for distribution in metadata.distributions():
            try:
                distribution.entry_points
            except Exception:
                try:
                    package = distribution.name
                except Exception:
                    package = None
                packages.add(package or "an unnamed package")
    except Exception:
        return ""
    return f" The packages whose entry points cannot be read: {', '.join(sorted(packages))}." if packages else ""


def installed() -> List[str]:
    """The harnesses a plugin is installed for, in order."""
    return sorted({harness for harness, _, _ in _entry_points()})


def find(harness: str) -> "Plugin":
    """The plugin installed for `harness`.

    Raises `PluginError` if none is installed, if two packages name different things for
    the harness, or if the one installed cannot be loaded. Two entry points are taken for
    one plugin only when they are written the same.
    """
    named: Dict[str, str] = {}
    for name, value, package in _entry_points():
        if name == harness:
            named.setdefault(value, package)
    if not named:
        others = installed()
        have = f"Plugins are installed for: {', '.join(others)}." if others else "No plugin is installed."
        raise PluginError(
            f"no plugin for the harness {harness!r} is installed in this Python. {have} "
            f"A plugin is a package with an entry point in the group {GROUP!r}."
        )
    if len(named) > 1:
        each = ", ".join(f"{value} (of {package})" for value, package in sorted(named.items()))
        raise PluginError(f"more than one plugin is installed for the harness {harness!r}: {each}. Keep one.")
    (value,) = named
    try:
        made = metadata.EntryPoint(harness, value, GROUP).load()()
    except Exception as error:
        raise PluginError(f"the plugin for {harness!r}, {value}, could not be loaded: {error!r}") from error
    return Plugin(harness, made)


class Plugin:
    """The plugin for one harness. `find` makes one; what the plugin gives is checked as it is asked for."""

    def __init__(self, harness: str, made: Any):
        self.harness = harness
        self._made = made

    def _method(self, name: str) -> Any:
        try:
            method = getattr(self._made, name, None)
        except Exception as error:
            raise PluginError(f"the plugin for {self.harness!r} could not be asked for `{name}`: {error!r}") from error
        if not callable(method):
            raise PluginError(f"the plugin for {self.harness!r} has no `{name}`, which Halley asks of a plugin")
        return method

    def adapter(self) -> Any:
        """The `atif` adapter that turns the harness's files into ATIF events."""
        method = self._method("adapter")
        try:
            adapter = method()
            reads_a_path = callable(getattr(adapter, "import_path", None))
        except Exception as error:
            raise PluginError(f"the plugin for {self.harness!r} could not give its adapter: {error!r}") from error
        if not reads_a_path:
            raise PluginError(
                f"the adapter of the plugin for {self.harness!r} has no `import_path`, the call by which "
                "an `atif` adapter reads a path"
            )
        return adapter

    def session_files(self, session_id: str) -> SessionFiles:
        """The files the harness keeps for a session, as they are now.

        Raises `NoSession` if the plugin gives `None`, which says the harness has no such
        session. Raises `PluginError` if the plugin fails, or if what it gives cannot be
        used: see the top of this file.
        """
        method = self._method("session_files")
        try:
            given = method(session_id)
            read = None if given is None else {kind: _read(given, kind) for kind in ("growing", "rewritten")}
        except Exception as error:
            raise PluginError(
                f"the plugin for {self.harness!r} could not say which files session {session_id!r} has: {error!r}"
            ) from error
        if read is None:
            raise NoSession(
                f"{self.harness} has no session {session_id!r}: its plugin's `session_files` gave None"
            )
        kinds = {kind: self._files(pairs, kind) for kind, pairs in read.items()}
        self._refuse_clashes(kinds)
        return SessionFiles(
            growing={str(name): path for name, path in kinds["growing"].items()},
            rewritten={str(name): path for name, path in kinds["rewritten"].items()},
        )

    def _files(self, pairs: Union[List[Tuple[Any, Any]], str], kind: str) -> Dict[PurePosixPath, Path]:
        """One kind of the files a plugin gave: each path, by the name the cassette will keep it under."""
        if isinstance(pairs, str):
            raise PluginError(f"what the plugin for {self.harness!r} gave as a session's files {pairs}")
        checked: Dict[PurePosixPath, Path] = {}
        for name, where in pairs:
            try:
                kept = _file_name(name)
            except CassetteError as error:
                raise PluginError(f"the plugin for {self.harness!r} gave a file of a session a name: {error}") from error
            if not isinstance(where, str) or not os.path.isabs(where) or "\0" in where:
                raise PluginError(
                    f"the plugin for {self.harness!r} says the file {name!r} of a session is at {where!r}, "
                    "which cannot be the absolute path of a file"
                )
            if kept in checked:
                raise PluginError(f"the plugin for {self.harness!r} gave the file {str(kept)!r} of a session twice")
            checked[kept] = Path(where)
        return checked

    def _refuse_clashes(self, kinds: Mapping[str, Mapping[PurePosixPath, Path]]) -> None:
        """Raise unless the files of both kinds can be laid out in one directory, each under its name."""
        both = sorted(set(kinds["growing"]) & set(kinds["rewritten"]))
        if both:
            raise PluginError(
                f"the plugin for {self.harness!r} gave the file {str(both[0])!r} of a session both as one "
                "that only grows and as one the harness rewrites"
            )
        names = set(kinds["growing"]) | set(kinds["rewritten"])
        for name in sorted(names):
            above = sorted(parent for parent in name.parents if parent in names)
            if above:
                raise PluginError(
                    f"the plugin for {self.harness!r} gave a session the files {str(above[0])!r} and "
                    f"{str(name)!r}, and the first is where the directory of the second would be"
                )


def _read(given: Any, kind: str) -> Union[List[Tuple[Any, Any]], str]:
    """One kind of the files as a plugin gave them: each name and where it is said to be.

    If what was given has no such mapping, a few words that say what it has in its place, for
    the plugin's author. A path-like object is given as what it stands for. What reading the
    plugin's answer raises is the caller's to turn into a `PluginError`.
    """
    files = getattr(given, kind, _ABSENT)
    if isinstance(files, Mapping):
        return [(name, os.fspath(where) if isinstance(where, os.PathLike) else where) for name, where in files.items()]
    if isinstance(given, Mapping):
        return (
            f"is a {type(given).__name__}, and `{kind}` is read as an attribute of what is given, not as a key. "
            f"An object such as `types.SimpleNamespace({kind}=...)` has the attribute"
        )
    if files is _ABSENT:
        return f"has no attribute `{kind}`"
    return f"has an attribute `{kind}` that is a {type(files).__name__}, not a mapping"
