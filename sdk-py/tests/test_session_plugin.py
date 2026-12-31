"""How the plugin for a harness is found.

A plugin is installed for a test as a package is: a directory on `sys.path` with a
`.dist-info` that holds the entry point, and a module beside it. Nothing of
`importlib.metadata` is replaced.
"""

import os
import subprocess
import sys
import textwrap

import pytest

from halley_sdk.session import plugin
from halley_sdk.session.plugin import PluginError

PLUGIN = """
    class Plugin:
        pass

    def make():
        return Plugin()
"""

METADATA = "Metadata-Version: 2.1\nName: {package}\nVersion: 1.0\n"


@pytest.fixture
def install(tmp_path, monkeypatch):
    """Install a package for the test, and give the directory it is in.

    `install(package, {harness: "module:name"}, {module: source})`. `metadata` is the text of
    its `METADATA`, or None for a package that has none. `entry_points` may be the bytes of
    its `entry_points.txt`.
    """
    modules = []

    def install(package, entry_points, sources=None, metadata=METADATA):
        site = tmp_path / f"site-{package}"
        # An installer writes the package's name into the directory's with `_` for `-`.
        info = site / f"{package.replace('-', '_')}-1.0.dist-info"
        info.mkdir(parents=True)
        if metadata is not None:
            (info / "METADATA").write_text(metadata.format(package=package))
        if not isinstance(entry_points, bytes):
            lines = [f"{harness} = {value}" for harness, value in entry_points.items()]
            entry_points = ("[halley.session_plugins]\n" + "\n".join(lines) + "\n").encode()
        (info / "entry_points.txt").write_bytes(entry_points)
        for module, source in (sources or {}).items():
            (site / f"{module}.py").write_text(textwrap.dedent(source))
            modules.append(module)
        monkeypatch.syspath_prepend(str(site))
        return site

    yield install
    for module in modules:
        sys.modules.pop(module, None)


# --- finding a plugin


def test_the_plugin_of_a_harness_is_found_by_its_entry_point(install):
    install("pkg-a", {"harness-a": "plugin_mod_a:Plugin"}, {"plugin_mod_a": PLUGIN})

    found = plugin.find("harness-a")

    assert found.harness == "harness-a"


def test_an_entry_point_may_name_a_function_that_gives_the_plugin(install):
    install("pkg-b", {"harness-b": "plugin_mod_b:make"}, {"plugin_mod_b": PLUGIN})

    assert plugin.find("harness-b").harness == "harness-b"


def test_the_harnesses_that_have_a_plugin_are_listed_once_each_in_order(install):
    install("pkg-c", {"harness-z": "plugin_mod_c:Plugin", "harness-m": "plugin_mod_c:Plugin"}, {"plugin_mod_c": PLUGIN})
    install("pkg-d", {"harness-m": "plugin_mod_c:Plugin"})

    listed = [harness for harness in plugin.installed() if harness in ("harness-m", "harness-z")]

    assert listed == ["harness-m", "harness-z"]


def test_a_harness_with_no_plugin_is_refused_and_the_installed_ones_are_named(install):
    install("pkg-e", {"harness-e": "plugin_mod_e:Plugin"}, {"plugin_mod_e": PLUGIN})

    with pytest.raises(PluginError) as refused:
        plugin.find("harness-none")

    assert "no plugin for the harness 'harness-none'" in str(refused.value)
    assert "harness-e" in str(refused.value)
    assert "halley.session_plugins" in str(refused.value)


@pytest.mark.parametrize("asked", ["h-case", "h-sep", "H_Sep", "H-Cas", "h"])
def test_a_harness_is_matched_by_its_name_as_it_is_written(install, asked):
    install("pkg-n", {"H-Case": "plugin_mod_n:Plugin", "h_sep": "plugin_mod_n:Plugin"}, {"plugin_mod_n": PLUGIN})

    with pytest.raises(PluginError, match=f"no plugin for the harness '{asked}'"):
        plugin.find(asked)

    assert plugin.find("H-Case").harness == "H-Case"


def test_with_no_plugin_installed_the_refusal_says_so(monkeypatch):
    monkeypatch.setattr(plugin, "_entry_points", lambda: [])

    with pytest.raises(PluginError, match="No plugin is installed"):
        plugin.find("harness-a")


def test_two_packages_that_give_different_plugins_for_one_harness_are_refused(install):
    install("pkg-f", {"harness-f": "plugin_mod_f:Plugin"}, {"plugin_mod_f": PLUGIN})
    install("pkg-g", {"harness-f": "plugin_mod_g:Plugin"}, {"plugin_mod_g": PLUGIN})

    with pytest.raises(PluginError) as refused:
        plugin.find("harness-f")

    message = str(refused.value)
    assert "more than one plugin" in message
    assert "plugin_mod_f:Plugin (of pkg-f)" in message
    assert "plugin_mod_g:Plugin (of pkg-g)" in message


def test_two_packages_that_name_the_same_plugin_are_not_a_clash(install):
    install("pkg-h", {"harness-h": "plugin_mod_h:Plugin"}, {"plugin_mod_h": PLUGIN})
    install("pkg-h-copy", {"harness-h": "plugin_mod_h:Plugin"})

    assert plugin.find("harness-h").harness == "harness-h"


def test_one_plugin_written_two_ways_by_two_packages_is_taken_for_two(install):
    install("pkg-t", {"harness-t": "plugin_mod_t:Plugin"}, {"plugin_mod_t": PLUGIN})
    install("pkg-u", {"harness-t": "plugin_mod_t : Plugin"})

    with pytest.raises(PluginError, match="more than one plugin is installed for the harness 'harness-t'"):
        plugin.find("harness-t")


# Python itself warns of a package with no name, from 3.12 on.
@pytest.mark.filterwarnings("ignore:Implicit None on return values:DeprecationWarning")
@pytest.mark.parametrize("metadata", [None, "Metadata-Version: 2.1\nVersion: 1.0\n"])
def test_a_package_that_gives_no_name_is_called_unnamed(install, metadata):
    install("pkg-o", {"harness-o": "plugin_mod_o:Plugin"}, {"plugin_mod_o": PLUGIN}, metadata=metadata)
    install("pkg-p", {"harness-o": "plugin_mod_p:Plugin"}, {"plugin_mod_p": PLUGIN})

    with pytest.raises(PluginError) as refused:
        plugin.find("harness-o")

    assert "plugin_mod_o:Plugin (of an unnamed package)" in str(refused.value)
    assert "plugin_mod_p:Plugin (of pkg-p)" in str(refused.value)


@pytest.mark.parametrize(
    "entry_points",
    [b"[halley.session_plugins]\na line with no equals sign\n", b"[halley.session_plugins]\nharness-q = \xff\xfe\n"],
)
def test_entry_points_that_cannot_be_read_are_a_refusal(install, entry_points):
    install("pkg-q", entry_points)

    with pytest.raises(PluginError, match="the entry points of the packages installed in this Python could not be read"):
        plugin.find("harness-q")
    with pytest.raises(PluginError, match="could not be read"):
        plugin.installed()


def test_an_entry_point_that_does_not_name_an_object_is_refused(install):
    install("pkg-r", {"harness-r": "not a module and a name"})

    with pytest.raises(PluginError):
        plugin.find("harness-r")


def test_a_plugin_whose_module_is_missing_is_refused(install):
    install("pkg-i", {"harness-i": "plugin_mod_missing:Plugin"})

    with pytest.raises(PluginError, match="plugin_mod_missing:Plugin, could not be loaded"):
        plugin.find("harness-i")


def test_a_plugin_that_fails_as_it_is_made_is_refused(install):
    source = """
        class Plugin:
            def __init__(self):
                raise RuntimeError("no store here")
    """
    install("pkg-j", {"harness-j": "plugin_mod_j:Plugin"}, {"plugin_mod_j": source})

    with pytest.raises(PluginError, match="could not be loaded: RuntimeError\\('no store here'\\)"):
        plugin.find("harness-j")


def test_what_a_plugin_raises_that_is_no_exception_goes_through_find(install):
    source = """
        class Plugin:
            def __init__(self):
                raise SystemExit(4)
    """
    install("pkg-v", {"harness-v": "plugin_mod_v:Plugin"}, {"plugin_mod_v": source})

    with pytest.raises(SystemExit):
        plugin.find("harness-v")


def test_an_entry_point_that_names_something_not_callable_is_refused(install):
    install("pkg-k", {"harness-k": "plugin_mod_k:PLUGIN"}, {"plugin_mod_k": "PLUGIN = 3\n"})

    with pytest.raises(PluginError, match="could not be loaded"):
        plugin.find("harness-k")


def test_none_of_this_imports_atif(install):
    """Another Python finds a plugin and has not loaded `atif`."""
    site = install("pkg-s", {"harness-s": "plugin_mod_s:Plugin"}, {"plugin_mod_s": PLUGIN})
    script = (
        "import sys\n"
        "from halley_sdk.session import plugin\n"
        "found = plugin.find('harness-s')\n"
        "assert 'harness-s' in plugin.installed()\n"
        "sys.exit(3 if 'atif' in sys.modules else 0)\n"
    )
    paths = [str(site)] + [path for path in sys.path if path]

    done = subprocess.run(
        [sys.executable, "-c", script],
        env={**os.environ, "PYTHONPATH": os.pathsep.join(paths)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert done.returncode == 0, done.stderr
