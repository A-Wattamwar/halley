"""How the plugin for a harness is found, and what is checked of what it gives.

A plugin is installed for a test as a package is: a directory on `sys.path` with a
`.dist-info` that holds the entry point, and a module beside it. Nothing of
`importlib.metadata` is replaced.
"""

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path, PurePosixPath
from types import MappingProxyType, SimpleNamespace

import pytest

from halley_sdk.session import plugin
from halley_sdk.session.plugin import NoSession, PluginError, SessionFiles

SESSION = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"

PLUGIN = """
    from types import SimpleNamespace

    class Adapter:
        def import_path(self, source, destination, *, options=None):
            return None

    class Plugin:
        def session_files(self, session_id):
            if session_id != "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10":
                return None
            return SimpleNamespace(
                growing={"log.jsonl": "/store/log.jsonl", "runs/./1.jsonl": "/store/runs/1.jsonl"},
                rewritten={"settings.json": "/store/settings.json"},
            )

        def adapter(self):
            return Adapter()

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


PAGE = Path(__file__).resolve().parents[2] / "docs" / "session-cassettes.md"


def _plugin(session_files=None, adapter=None):
    """A `Plugin` around an object with the methods given."""
    made = SimpleNamespace()
    if session_files is not None:
        made.session_files = session_files
    if adapter is not None:
        made.adapter = adapter
    return plugin.Plugin("harness-a", made)


def _gives(growing=None, rewritten=None):
    """A plugin whose every session has the files given."""
    return _plugin(session_files=lambda session_id: SimpleNamespace(growing=growing or {}, rewritten=rewritten or {}))


class _Raises:
    """An object whose every attribute raises when it is read."""

    def __getattr__(self, name):
        raise RuntimeError(f"no {name} here")


# --- finding a plugin


def test_the_plugin_of_a_harness_is_found_by_its_entry_point(install):
    install("pkg-a", {"harness-a": "plugin_mod_a:Plugin"}, {"plugin_mod_a": PLUGIN})

    found = plugin.find("harness-a")

    assert found.harness == "harness-a"
    assert found.session_files(SESSION) == SessionFiles(
        growing={"log.jsonl": Path("/store/log.jsonl"), "runs/1.jsonl": Path("/store/runs/1.jsonl")},
        rewritten={"settings.json": Path("/store/settings.json")},
    )
    assert callable(found.adapter().import_path)


def test_an_entry_point_may_name_a_function_that_gives_the_plugin(install):
    install("pkg-b", {"harness-b": "plugin_mod_b:make"}, {"plugin_mod_b": PLUGIN})

    assert set(plugin.find("harness-b").session_files(SESSION).rewritten) == {"settings.json"}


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


@pytest.mark.parametrize("asked", ["h-case", "h-sep", "H_Sep", "H-Cas", "h", " H-Case", "H-Case "])
def test_a_harness_is_matched_by_its_name_as_it_is_written(install, asked):
    install("pkg-n", {"H-Case": "plugin_mod_n:Plugin", "h_sep": "plugin_mod_n:Plugin"}, {"plugin_mod_n": PLUGIN})

    with pytest.raises(PluginError, match=f"no plugin for the harness '{asked}'"):
        plugin.find(asked)

    assert plugin.find("H-Case").harness == "H-Case"


def test_a_name_in_another_group_of_entry_points_is_not_a_plugin(install):
    # As a package has it that gives an `atif` adapter under the harness's name, and no plugin.
    install("pkg-other-group", b"[atif.adapters]\nharness-o = plugin_mod_o:Plugin\n", {"plugin_mod_o": PLUGIN})

    with pytest.raises(PluginError, match="no plugin for the harness 'harness-o'"):
        plugin.find("harness-o")
    assert "harness-o" not in plugin.installed()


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
def test_entry_points_that_cannot_be_read_are_a_refusal_that_names_the_package(install, entry_points):
    install("pkg-q", entry_points)

    with pytest.raises(PluginError) as refused:
        plugin.find("harness-q")
    assert "the entry points of the packages installed in this Python could not be read" in str(refused.value)
    assert str(refused.value).endswith(" The packages whose entry points cannot be read: pkg-q.")
    with pytest.raises(PluginError, match="could not be read"):
        plugin.installed()


def test_an_entry_point_of_another_kind_that_python_refuses_stops_the_read_and_is_named(install):
    # Up to Python 3.14 this value is read as it is. Python 3.15 checks a value when it reads
    # it, and the read of every package's entry points stops at this one.
    install("pkg-good", {"harness-good": "plugin_mod_good:Plugin"}, {"plugin_mod_good": PLUGIN})
    install("pkg-odd", b"[console_scripts]\nsome-tool = some tool:main\n")

    if sys.version_info < (3, 15):
        assert plugin.find("harness-good").harness == "harness-good"
    else:
        with pytest.raises(PluginError) as refused:
            plugin.find("harness-good")
        assert str(refused.value).endswith(" The packages whose entry points cannot be read: pkg-odd.")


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
    """Another Python finds a plugin, and asks it for its files and its adapter, and has not loaded `atif`."""
    site = install("pkg-s", {"harness-s": "plugin_mod_s:Plugin"}, {"plugin_mod_s": PLUGIN})
    script = (
        "import sys\n"
        "from halley_sdk.session import plugin\n"
        "found = plugin.find('harness-s')\n"
        "assert len(found.session_files('0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10').growing) == 2\n"
        "found.adapter()\n"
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


# --- the adapter


def test_a_plugin_without_an_adapter_is_refused():
    with pytest.raises(PluginError, match="has no `adapter`") as refused:
        _plugin().adapter()

    assert "could not" not in str(refused.value)


def test_an_adapter_that_is_not_a_method_is_refused():
    made = SimpleNamespace(adapter=3)

    with pytest.raises(PluginError, match="has no `adapter`"):
        plugin.Plugin("harness-a", made).adapter()


def test_an_adapter_that_cannot_read_a_path_is_refused():
    with pytest.raises(PluginError, match="has no `import_path`"):
        _plugin(adapter=lambda: SimpleNamespace(convert=lambda: None)).adapter()


def test_an_adapter_whose_import_path_is_not_a_method_is_refused():
    with pytest.raises(PluginError, match="has no `import_path`"):
        _plugin(adapter=lambda: SimpleNamespace(import_path=3)).adapter()


@pytest.mark.parametrize("error", [KeyError("no such module"), PluginError("the plugin's own")])
def test_a_plugin_that_fails_to_give_its_adapter_is_refused(error):
    def adapter():
        raise error

    with pytest.raises(PluginError) as refused:
        _plugin(adapter=adapter).adapter()

    assert f"could not give its adapter: {error!r}" in str(refused.value)


def test_what_a_plugin_raises_that_is_no_exception_goes_through_its_adapter():
    def adapter():
        raise SystemExit(4)

    with pytest.raises(SystemExit):
        _plugin(adapter=adapter).adapter()


def test_an_adapter_that_fails_as_it_is_looked_at_is_refused():
    with pytest.raises(PluginError, match="could not give its adapter: RuntimeError\\('no import_path here'\\)"):
        _plugin(adapter=_Raises).adapter()


def test_a_plugin_that_fails_as_it_is_asked_for_a_method_is_refused():
    with pytest.raises(PluginError, match="could not be asked for `adapter`: RuntimeError\\('no adapter here'\\)"):
        plugin.Plugin("harness-a", _Raises()).adapter()


# --- the files of a session


def test_a_plugin_without_session_files_is_refused():
    with pytest.raises(PluginError, match="has no `session_files`") as refused:
        _plugin().session_files(SESSION)

    assert "could not" not in str(refused.value)


def test_a_session_the_harness_does_not_have_is_told_apart_from_a_failure(install):
    install("pkg-l", {"harness-l": "plugin_mod_l:Plugin"}, {"plugin_mod_l": PLUGIN})

    with pytest.raises(NoSession, match="harness-l has no session 'other': its plugin's `session_files` gave None") as refused:
        plugin.find("harness-l").session_files("other")

    assert isinstance(refused.value, PluginError)


@pytest.mark.parametrize(
    "error",
    [
        KeyError("sessions_dir"),
        IndexError("list index out of range"),
        LookupError("gone"),
        NoSession("the plugin's own"),
        PluginError("the plugin's own"),
    ],
)
def test_an_exception_of_a_plugin_is_a_failure_and_not_a_missing_session(error):
    def session_files(session_id):
        raise error

    with pytest.raises(PluginError) as refused:
        _plugin(session_files=session_files).session_files(SESSION)

    assert not isinstance(refused.value, NoSession)
    assert f"could not say which files session '{SESSION}' has: {error!r}" in str(refused.value)


def test_what_a_plugin_raises_that_is_no_exception_goes_through_session_files():
    def session_files(session_id):
        raise SystemExit(4)

    with pytest.raises(SystemExit):
        _plugin(session_files=session_files).session_files(SESSION)


def _a_property_that_raises():
    class Files:
        rewritten = {}

        @property
        def growing(self):
            raise RuntimeError("the store is gone")

    return Files()


def _a_mapping_that_cannot_be_listed():
    class Listing(dict):
        def items(self):
            raise OSError("cannot list")

    return SimpleNamespace(growing=Listing(a="/store/a"), rewritten={})


def _a_path_that_raises():
    class Where(os.PathLike):
        def __fspath__(self):
            raise RuntimeError("no path")

    return SimpleNamespace(growing={"a": Where()}, rewritten={})


def _a_path_that_is_a_number():
    class Where(os.PathLike):
        def __fspath__(self):
            return 7

    return SimpleNamespace(growing={}, rewritten={"a": Where()})


@pytest.mark.parametrize(
    "answer", [_a_property_that_raises, _a_mapping_that_cannot_be_listed, _a_path_that_raises, _a_path_that_is_a_number]
)
def test_an_answer_that_fails_as_it_is_read_is_a_failure_of_the_plugin(answer):
    with pytest.raises(PluginError, match="could not say which files session"):
        _plugin(session_files=lambda session_id: answer()).session_files(SESSION)


def test_files_given_as_halleys_own_object_are_checked_like_any_other():
    given = SessionFiles(growing={"runs/./1.jsonl": "/store/1.jsonl"}, rewritten={"settings.json": Path("/store/s")})

    assert _plugin(session_files=lambda session_id: given).session_files(SESSION) == SessionFiles(
        growing={"runs/1.jsonl": Path("/store/1.jsonl")}, rewritten={"settings.json": Path("/store/s")}
    )


def test_a_mapping_that_is_not_a_dict_is_taken():
    files = _gives(growing=MappingProxyType({"log.jsonl": "/store/log.jsonl"}), rewritten=MappingProxyType({}))

    assert files.session_files(SESSION).growing == {"log.jsonl": Path("/store/log.jsonl")}


def test_the_example_plugin_on_the_design_page_is_one_halley_takes(tmp_path, monkeypatch):
    if not PAGE.is_file():
        pytest.skip("the design page is not beside these tests")
    blocks = re.findall(r"```python\n(.*?)```", PAGE.read_text(), flags=re.DOTALL)
    (example,) = [block for block in blocks if "class SomePlugin" in block]
    names = {}
    exec(example, names)
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / ".some-harness" / "sessions" / SESSION
    directory.mkdir(parents=True)

    found = plugin.Plugin("some-harness", names["SomePlugin"]())

    files = found.session_files(SESSION)
    assert files.growing == {"log.jsonl": directory / "log.jsonl"}
    assert files.rewritten == {"settings.json": directory / "settings.json"}
    with pytest.raises(NoSession):
        found.session_files("a-session-the-harness-does-not-have")
    assert callable(found.adapter().import_path)


@pytest.mark.parametrize(
    "given, says",
    [
        # The keys are there, and Halley reads attributes.
        ({"growing": {}, "rewritten": {}}, "is a dict, and `growing` is read as an attribute of what is given, not as a key"),
        ({}, "is a dict, and `growing` is read as an attribute"),
        (SimpleNamespace(growing={}), "has no attribute `rewritten`"),
        (SimpleNamespace(rewritten={}), "has no attribute `growing`"),
        (SimpleNamespace(growing=None, rewritten={}), "has an attribute `growing` that is a NoneType, not a mapping"),
        (
            SimpleNamespace(growing=[("log.jsonl", "/store/log.jsonl")], rewritten={}),
            "has an attribute `growing` that is a list, not a mapping",
        ),
        (
            SimpleNamespace(growing=SimpleNamespace(items=lambda: []), rewritten={}),
            "has an attribute `growing` that is a SimpleNamespace, not a mapping",
        ),
    ],
)
def test_what_does_not_hold_both_kinds_of_files_is_refused_and_the_refusal_says_what_it_holds(given, says):
    with pytest.raises(PluginError) as refused:
        _plugin(session_files=lambda session_id: given).session_files(SESSION)

    assert f"what the plugin for 'harness-a' gave as a session's files {says}" in str(refused.value)
    assert "could not" not in str(refused.value)


@pytest.mark.parametrize("one, other", [("Log.jsonl", "log.jsonl"), ("caf\u00e9.jsonl", "cafe\u0301.jsonl")])
def test_names_that_differ_only_in_case_or_in_unicode_form_are_two_names(one, other):
    # On a file system that takes such a pair for one path they are one file in the cassette.
    # That is a stated limit of the cassette, and nothing here refuses them.
    files = _gives(growing={one: "/store/a"}, rewritten={other: "/store/b"}).session_files(SESSION)

    assert list(files.growing) == [one]
    assert list(files.rewritten) == [other]


@pytest.mark.parametrize(
    "name", ["/etc/passwd", "../log.jsonl", "runs/../../log.jsonl", "", ".", 7, "a\0b", PurePosixPath("log.jsonl")]
)
def test_a_name_the_cassette_cannot_keep_a_file_under_is_refused(name):
    with pytest.raises(PluginError, match="gave a file of a session a name"):
        _gives(growing={name: "/store/log.jsonl"}).session_files(SESSION)


@pytest.mark.parametrize("path", ["log.jsonl", "./log.jsonl", b"/store/log.jsonl", "/store/log\0.jsonl", None, 7])
def test_a_file_that_is_not_at_an_absolute_path_is_refused(path):
    with pytest.raises(PluginError, match="which cannot be the absolute path of a file"):
        _gives(rewritten={"settings.json": path}).session_files(SESSION)


def test_one_name_as_both_kinds_is_refused():
    with pytest.raises(PluginError, match="'state.json' of a session both as"):
        _gives(growing={"state.json": "/store/a"}, rewritten={"state.json": "/store/a"}).session_files(SESSION)


def test_one_name_as_both_kinds_is_refused_wherever_it_comes_among_the_names():
    with pytest.raises(PluginError, match="'x' of a session both as"):
        _gives(growing={"a": "/store/a", "x": "/store/x"}, rewritten={"b": "/store/b", "x": "/store/x"}).session_files(
            SESSION
        )


def test_one_name_as_both_kinds_is_refused_however_it_is_written():
    with pytest.raises(PluginError, match="'runs/1.jsonl' of a session both as"):
        _gives(growing={"runs/./1.jsonl": "/store/a"}, rewritten={"runs//1.jsonl": "/store/a"}).session_files(SESSION)


@pytest.mark.parametrize("kind", ["growing", "rewritten"])
def test_one_name_given_twice_in_a_kind_is_refused(kind):
    twice = {"runs/1.jsonl": "/store/a", "runs/./1.jsonl": "/store/b"}

    with pytest.raises(PluginError, match="gave the file 'runs/1.jsonl' of a session twice"):
        _gives(**{kind: twice}).session_files(SESSION)


@pytest.mark.parametrize(
    "growing, rewritten",
    [
        ({"runs": "/store/a", "runs/1.jsonl": "/store/b"}, {}),
        ({}, {"runs": "/store/a", "runs/sub/1.json": "/store/b"}),
        ({"runs": "/store/a"}, {"runs/1.json": "/store/b"}),
        ({"runs/1.jsonl": "/store/b"}, {"runs": "/store/a"}),
    ],
)
def test_a_file_named_where_the_directory_of_another_would_be_is_refused(growing, rewritten):
    with pytest.raises(PluginError, match="the files 'runs' and 'runs/.*1.jsonl?', and the first is where"):
        _gives(growing=growing, rewritten=rewritten).session_files(SESSION)


def test_names_that_only_begin_alike_are_not_taken_for_a_clash():
    files = _gives(growing={"runs": "/store/a", "runs.jsonl": "/store/b"}, rewritten={"runs-1/x": "/store/c"})

    assert files.session_files(SESSION) == SessionFiles(
        growing={"runs": Path("/store/a"), "runs.jsonl": Path("/store/b")},
        rewritten={"runs-1/x": Path("/store/c")},
    )
