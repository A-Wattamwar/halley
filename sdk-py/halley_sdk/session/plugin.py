"""How the plugin for a harness is found, and what it is asked.

The session commands are the same for every harness. What differs by harness lives in a
plugin: a Python package installed beside Halley. A plugin says which harness it is for by
an entry point in the group `halley.session_plugins`, named for the harness:

    [project.entry-points."halley.session_plugins"]
    some-harness = "some_package:SomePlugin"

The harness's name is matched as it is written: `Some-Harness` is not `some-harness`. The
entry point names a class, or a function, that is called with no arguments and gives the
plugin.

A plugin does not have to import Halley. An `Exception` it raises as it is loaded comes out
as a `PluginError`. What is not one, such as `SystemExit`, goes through.

No harness is known here. Stdlib only.
"""

from importlib import metadata
from typing import Any, Dict, List, Tuple

GROUP = "halley.session_plugins"


class PluginError(Exception):
    """The plugin for a harness cannot be found, or cannot be used."""


def _entry_points() -> List[Tuple[str, str, str]]:
    """Each plugin entry point installed: the harness, what it names, and the package it is of.

    Raises `PluginError` if the entry points of the installed packages cannot be read. One
    package whose entry points are not written as they should be can stop the read for all.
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
            f"the entry points of the packages installed in this Python could not be read: {error!r}"
        ) from error
    return found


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
    """The plugin for one harness. `find` makes one."""

    def __init__(self, harness: str, made: Any):
        self.harness = harness
        self._made = made
