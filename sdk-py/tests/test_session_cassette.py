"""A session cassette's directory: where it is, who can read it, and how it is added to.

Every file a test adds is written by the test. No recorded session is read.
"""

import fcntl
import hashlib
import io
import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from halley_sdk.session import cassette
from halley_sdk.session.cassette import Added, Cassette, CassetteError, InsideWorkTree

ROOT = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A home of the test's own, and an environment that names no directory and no repository.

    Nothing is read from or written to the real home, and git is not steered by the variables
    it has when the tests run from a git hook.
    """
    assert not any((path / ".git").exists() for path in (tmp_path, *tmp_path.parents)), (
        f"these tests need a temporary directory outside any git work tree, and {tmp_path} is in one"
    )
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("HALLEY_SESSIONS_DIR", raising=False)
    for name in [name for name in os.environ if name.startswith("GIT_")]:
        monkeypatch.delenv(name)
    return home


@pytest.fixture
def umask():
    """Set the umask for one test, and put the old one back after it."""
    old = os.umask(0o022)

    def set_umask(mask: int) -> None:
        os.umask(mask)

    yield set_umask
    os.umask(old)


# ── Where cassettes are kept ──────────────────────────────────────────────

def test_cassettes_are_kept_under_the_home_directory(home):
    assert cassette.sessions_dir() == home / ".halley" / "sessions"


def test_the_environment_names_another_directory(tmp_path, monkeypatch):
    monkeypatch.setenv("HALLEY_SESSIONS_DIR", str(tmp_path / "elsewhere"))
    assert cassette.sessions_dir() == tmp_path / "elsewhere"


@pytest.mark.parametrize("named", ["~/sessions", "sessions", "./sessions"])
def test_the_directory_the_environment_names_must_be_absolute(monkeypatch, named):
    monkeypatch.setenv("HALLEY_SESSIONS_DIR", named)
    with pytest.raises(CassetteError, match="not an absolute path"):
        cassette.sessions_dir()


def test_an_empty_name_in_the_environment_is_no_name(home, monkeypatch):
    monkeypatch.setenv("HALLEY_SESSIONS_DIR", "")
    assert cassette.sessions_dir() == home / ".halley" / "sessions"


def test_a_cassette_is_named_by_its_root_session(tmp_path):
    assert Cassette(tmp_path, ROOT).directory == tmp_path / ROOT


def test_making_a_cassette_object_touches_nothing(tmp_path):
    Cassette(tmp_path / "sessions", ROOT)
    assert not (tmp_path / "sessions").exists()


# ── The session id ────────────────────────────────────────────────────────

@pytest.mark.parametrize("session_id", [ROOT, "session_01-a.b", "a", "2026.12.30", "x" * 128])
def test_a_plain_session_id_is_taken(tmp_path, session_id):
    assert Cassette(tmp_path, session_id).directory.name == session_id


@pytest.mark.parametrize(
    "session_id",
    ["", ".", "..", "a/b", "/abs", "../up", ".hidden", "-option", "a b", "a\x00b", "a\n", "x" * 129, None, 7],
)
def test_a_session_id_that_is_not_one_plain_component_is_refused(tmp_path, session_id):
    with pytest.raises(CassetteError):
        Cassette(tmp_path, session_id)


# ── Who can read it ───────────────────────────────────────────────────────

@pytest.mark.parametrize("mask", [0o000, 0o022, 0o077, 0o777])
def test_every_directory_made_is_private_whatever_the_umask(tmp_path, umask, mask):
    sessions = tmp_path / "halley" / "sessions"
    umask(mask)
    with Cassette(sessions, ROOT).writing():
        pass
    made = [
        tmp_path / "halley",
        sessions,
        sessions / ROOT,
        sessions / ROOT / "raw",
        sessions / ROOT / "blobs",
        sessions / ROOT / "blobs" / "sha256",
    ]
    assert {str(path): oct(_mode(path)) for path in made} == {str(path): "0o700" for path in made}


def test_a_directory_that_exists_is_left_as_it_is(tmp_path):
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    os.chmod(sessions, 0o755)
    with Cassette(sessions, ROOT).writing():
        pass
    assert _mode(sessions) == 0o755
    assert _mode(sessions / ROOT) == 0o700


def test_writing_again_keeps_what_is_there(tmp_path):
    with Cassette(tmp_path, ROOT).writing():
        pass
    (tmp_path / ROOT / "raw" / "kept").write_text("kept")
    with Cassette(tmp_path, ROOT).writing():
        pass
    assert (tmp_path / ROOT / "raw" / "kept").read_text() == "kept"


def test_a_file_where_the_cassette_would_go_is_an_error(tmp_path):
    (tmp_path / ROOT).write_text("not a directory")
    with pytest.raises(OSError):
        with Cassette(tmp_path, ROOT).writing():
            pass


# ── Not where git could commit it ─────────────────────────────────────────

def _repository(path):
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "--quiet", str(path)], check=True)
    return path


def _make(sessions) -> None:
    with Cassette(sessions, ROOT).writing():
        pass


def test_a_cassette_inside_a_work_tree_is_refused_and_nothing_is_made(tmp_path):
    repo = _repository(tmp_path / "repo")
    with pytest.raises(InsideWorkTree, match="git does not ignore it"):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def test_a_cassette_that_git_ignores_is_made(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT / "raw").is_dir()


def test_a_cassette_that_comes_to_be_inside_a_work_tree_is_refused_from_then_on(tmp_path):
    _make(tmp_path / "project" / "sessions")
    subprocess.run(["git", "init", "--quiet", str(tmp_path / "project")], check=True)
    with pytest.raises(InsideWorkTree):
        _make(tmp_path / "project" / "sessions")


def test_a_cassette_that_only_a_rule_for_directories_ignores_is_made(tmp_path):
    # The cassette's directory does not exist yet, so git has to be told it is one.
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/*/\n")
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT / "raw").is_dir()


def test_an_ignored_cassette_that_holds_a_tracked_file_is_refused(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    _make(repo / "sessions")
    tracked = repo / "sessions" / ROOT / "raw" / "tracked"
    tracked.write_text("in the index")
    subprocess.run(["git", "-C", str(repo), "add", "--force", str(tracked)], check=True)
    with pytest.raises(InsideWorkTree):
        _make(repo / "sessions")


def test_a_work_tree_reached_through_a_link_is_refused(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / "data").mkdir()
    (tmp_path / "sessions").symlink_to(repo / "data")
    with pytest.raises(InsideWorkTree):
        _make(tmp_path / "sessions")
    assert list((repo / "data").iterdir()) == []


def test_without_git_a_work_tree_reached_through_a_link_is_refused(tmp_path, monkeypatch):
    # The `.git` is above the directory the link leads to, not above the link.
    repo = _repository(tmp_path / "repo")
    (repo / "data").mkdir()
    (tmp_path / "sessions").symlink_to(repo / "data")
    monkeypatch.setattr(cassette, "_git", lambda *arguments, **options: None)
    with pytest.raises(InsideWorkTree):
        _make(tmp_path / "sessions")
    assert list((repo / "data").iterdir()) == []


def test_a_cassette_that_git_ignores_is_made_through_a_link_too(tmp_path):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("data/\n")
    (repo / "data").mkdir()
    (tmp_path / "sessions").symlink_to(repo / "data")
    _make(tmp_path / "sessions")
    assert (repo / "data" / ROOT).is_dir()


def test_git_is_asked_about_the_cassette_and_not_the_repository_the_environment_names(tmp_path, monkeypatch):
    # The environment names a repository that ignores everything, with `repo` as its work tree.
    repo = _repository(tmp_path / "repo")
    other = _repository(tmp_path / "other")
    (other / ".git" / "info").mkdir(exist_ok=True)
    (other / ".git" / "info" / "exclude").write_text("*\n")
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(repo))
    with pytest.raises(InsideWorkTree):
        _make(repo / "sessions")


def _a_configuration_that_ignores_everything(tmp_path, at):
    """Write, at `at`, a git configuration whose `core.excludesFile` ignores every path."""
    (tmp_path / "ignore-all").write_text("*\n")
    at.write_text(f"[core]\n\texcludesFile = {tmp_path / 'ignore-all'}\n")


# Git is asked twice: with the `GIT_CONFIG_` variables of the environment, and without them.
# What the refusal says tells which answer refused.
WITH = r"git does not ignore it\. "
WITHOUT = "git ignores it only with configuration given for this run"


@pytest.mark.parametrize("name", ["GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM"])
def test_a_configuration_file_the_environment_names_cannot_make_git_ignore_a_cassette(tmp_path, monkeypatch, name):
    # A git that is run later without the variable does not read the file, and would add the cassette.
    repo = _repository(tmp_path / "repo")
    _a_configuration_that_ignores_everything(tmp_path, tmp_path / "gitconfig")
    monkeypatch.setenv(name, str(tmp_path / "gitconfig"))
    with pytest.raises(InsideWorkTree, match=WITHOUT):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def test_a_cassette_that_git_ignores_with_the_file_the_environment_names_and_without_it_is_made(
    tmp_path, home, monkeypatch
):
    repo = _repository(tmp_path / "repo")
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    _a_configuration_that_ignores_everything(tmp_path, tmp_path / "gitconfig")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def test_a_configuration_file_the_environment_tells_git_to_pass_over_is_not_read(tmp_path, home, monkeypatch):
    # The caller's git does not read `~/.gitconfig` here, so it would add the cassette.
    repo = _repository(tmp_path / "repo")
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def _a_system_file_alone_ignores_everything_for_the_callers_git(tmp_path, home, monkeypatch):
    """The caller's git passes over `~/.gitconfig`, and reads a system file the environment names.

    Each of the two files ignores every path.
    """
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    _a_configuration_that_ignores_everything(tmp_path, tmp_path / "system")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_SYSTEM", str(tmp_path / "system"))


def test_git_reads_the_system_configuration_file_the_environment_names(tmp_path, home, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _a_system_file_alone_ignores_everything_for_the_callers_git(tmp_path, home, monkeypatch)
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def test_a_system_configuration_file_the_environment_tells_git_to_pass_over_is_not_read(tmp_path, home, monkeypatch):
    repo = _repository(tmp_path / "repo")
    _a_system_file_alone_ignores_everything_for_the_callers_git(tmp_path, home, monkeypatch)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def _name_an_excludes_file(monkeypatch, by, file) -> None:
    """Put `core.excludesFile=<file>` in the environment, in the variables `by` names."""
    if by == "GIT_CONFIG_COUNT":
        monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
        monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.excludesFile")
        monkeypatch.setenv("GIT_CONFIG_VALUE_0", str(file))
    else:
        # As `git -c core.excludesFile=<file>` hands it to the commands it runs.
        monkeypatch.setenv("GIT_CONFIG_PARAMETERS", f"'core.excludesFile={file}'")


@pytest.mark.parametrize("by", ["GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"])
def test_configuration_the_environment_gives_as_a_command_line_would_cannot_make_git_ignore_a_cassette(
    tmp_path, monkeypatch, by
):
    repo = _repository(tmp_path / "repo")
    (tmp_path / "ignore-all").write_text("*\n")
    _name_an_excludes_file(monkeypatch, by, tmp_path / "ignore-all")
    with pytest.raises(InsideWorkTree, match=WITHOUT):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


@pytest.mark.parametrize("by", ["GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"])
def test_git_reads_the_configuration_the_environment_gives_as_a_command_line_would(tmp_path, home, monkeypatch, by):
    # `~/.gitconfig` ignores every path. The environment names another excludes file, with no
    # rule in it, so the caller's git would add the cassette.
    repo = _repository(tmp_path / "repo")
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    (tmp_path / "ignore-nothing").write_text("")
    _name_an_excludes_file(monkeypatch, by, tmp_path / "ignore-nothing")
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def test_the_refusal_of_a_cassette_git_does_not_ignore_names_no_place_for_a_rule(tmp_path):
    repo = _repository(tmp_path / "repo")
    with pytest.raises(InsideWorkTree) as refusal:
        _make(repo / "sessions")
    assert str(refusal.value).endswith("with HALLEY_SESSIONS_DIR, or have git ignore this one.")


def test_the_refusal_after_a_c_option_says_where_a_rule_counts(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    (tmp_path / "ignore-all").write_text("*\n")
    _name_an_excludes_file(monkeypatch, "GIT_CONFIG_PARAMETERS", tmp_path / "ignore-all")
    with pytest.raises(InsideWorkTree) as refusal:
        _make(repo / "sessions")
    said = str(refusal.value)
    assert "a `git -c` option" in said
    assert said.endswith("have git ignore this one by a rule in a .gitignore or in the repository's info/exclude.")


@pytest.mark.parametrize("name", ["GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY"])
def test_a_variable_that_ties_git_to_another_repository_is_left_out(tmp_path, monkeypatch, name):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    monkeypatch.setenv(name, str(tmp_path / "of-another-repository"))
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def test_an_index_the_environment_names_is_left_out(tmp_path, monkeypatch):
    # Another repository's index holds a file at the cassette's own path. Git says a path with
    # a tracked file under it is not ignored, so that index, if it were read, would refuse this.
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    other = _repository(tmp_path / "other")
    tracked = other / "sessions" / ROOT / "raw" / "tracked"
    tracked.parent.mkdir(parents=True)
    tracked.write_text("in the other index")
    subprocess.run(["git", "-C", str(other), "add", "--force", str(tracked)], check=True)
    monkeypatch.setenv("GIT_INDEX_FILE", str(other / ".git" / "index"))
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def test_a_work_tree_the_environment_names_alone_cannot_make_git_ignore_a_cassette(tmp_path, monkeypatch):
    # The directory above `repo` ignores everything, and the environment names it as the work tree.
    repo = _repository(tmp_path / "repo")
    (tmp_path / ".gitignore").write_text("*\n")
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path))
    with pytest.raises(InsideWorkTree, match="git does not ignore it"):
        _make(repo / "sessions")


@pytest.mark.parametrize(
    "name, value",
    [
        # `git --literal-pathspecs` sets the first for every program it starts.
        ("GIT_LITERAL_PATHSPECS", "1"),
        ("GIT_GLOB_PATHSPECS", "1"),
        ("GIT_NOGLOB_PATHSPECS", "1"),
        ("GIT_ICASE_PATHSPECS", "1"),
        ("GIT_CEILING_DIRECTORIES", "the repository"),
    ],
)
def test_a_variable_that_is_not_configuration_does_not_stop_git_from_answering(tmp_path, monkeypatch, name, value):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    # The process stands in the repository. None of these makes the check ask git there with
    # the environment as it is, where each of the first four stops git from answering.
    _stand_in(monkeypatch, repo, **{name: repo if value == "the repository" else value})
    _make(repo / "sessions")
    # Once the directory is there, git is asked in it, below the ceiling.
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def _stand_in(monkeypatch, directory, **variables) -> None:
    """Run the rest of the test from `directory`, with these variables in the environment."""
    directory.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(directory)
    for name, value in variables.items():
        monkeypatch.setenv(name, str(value))


# The work tree that the environment names. No `.git` is in it or above it.

def test_a_cassette_inside_the_work_tree_the_environment_names_is_refused(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _stand_in(monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree)
    with pytest.raises(InsideWorkTree, match="git does not ignore it"):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_a_cassette_that_the_repository_the_environment_names_ignores_is_made(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    (other / ".git" / "info").mkdir(exist_ok=True)
    (other / ".git" / "info" / "exclude").write_text("sessions/\n")
    tree.mkdir()
    _stand_in(monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree)
    _make(tree / "sessions")
    _make(tree / "sessions")
    assert (tree / "sessions" / ROOT).is_dir()


def test_a_work_tree_whose_path_is_not_utf_8_is_refused_as_any_other(tmp_path, monkeypatch):
    other = _repository(tmp_path / "other")
    tree = Path(os.fsdecode(os.fsencode(tmp_path / "tree-") + b"\xe9"))
    try:
        tree.mkdir()
    except OSError:
        pytest.skip("this file system takes no name that is not UTF-8")
    _stand_in(monkeypatch, tree, GIT_DIR=other / ".git")
    with pytest.raises(InsideWorkTree, match="git does not ignore it"):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_in_the_work_tree_the_environment_names_its_configuration_cannot_make_git_ignore_a_cassette(
    tmp_path, monkeypatch
):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    (tmp_path / "ignore-all").write_text("*\n")
    _name_an_excludes_file(monkeypatch, "GIT_CONFIG_COUNT", tmp_path / "ignore-all")
    _stand_in(monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree)
    with pytest.raises(InsideWorkTree, match=WITHOUT):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_in_the_work_tree_the_environment_names_git_reads_the_configuration_it_gives(tmp_path, home, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    _stand_in(
        monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree, GIT_CONFIG_GLOBAL=os.devnull
    )
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_configuration_git_cannot_read_does_not_hide_the_work_tree_the_environment_names(tmp_path, monkeypatch):
    # Git stops at a count it cannot read, so with it git names no work tree. A git without
    # the variable names one, and would add the cassette.
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _stand_in(
        monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree, GIT_CONFIG_COUNT="x"
    )
    with pytest.raises(InsideWorkTree, match="could not say"):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_a_file_only_the_callers_git_passes_over_does_not_hide_the_work_tree_the_environment_names(
    tmp_path, home, monkeypatch
):
    # The other way round: `~/.gitconfig` is not a configuration file, and a git without the
    # variable stops at it. The caller's git passes over it, names the work tree, and would
    # add the cassette.
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    (home / ".gitconfig").write_text("[core\n")
    _stand_in(
        monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree, GIT_CONFIG_GLOBAL=os.devnull
    )
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_git_is_given_a_variable_that_was_set_past_os_environ(tmp_path, home, monkeypatch):
    # `os.putenv` sets a variable for the processes this one starts, and `os.environ` does not
    # show it. Here it tells the caller's git to pass over a `~/.gitconfig` that ignores every path.
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _a_configuration_that_ignores_everything(tmp_path, home / ".gitconfig")
    _stand_in(monkeypatch, tmp_path / "elsewhere", GIT_DIR=other / ".git", GIT_WORK_TREE=tree)
    os.putenv("GIT_CONFIG_GLOBAL", os.devnull)
    try:
        with pytest.raises(InsideWorkTree, match="git does not ignore it"):
            _make(tree / "sessions")
    finally:
        os.unsetenv("GIT_CONFIG_GLOBAL")
    assert list(tree.iterdir()) == []


def test_a_work_tree_whose_name_ends_in_a_newline_is_refused_as_any_other(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree\n"
    try:
        tree.mkdir()
    except OSError:
        pytest.skip("this file system takes no name with a newline in it")
    _stand_in(monkeypatch, tree, GIT_DIR=other / ".git")
    with pytest.raises(InsideWorkTree, match="git does not ignore it"):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_a_cassette_outside_the_work_tree_the_environment_names_is_made(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    _stand_in(monkeypatch, tree, GIT_DIR=other / ".git", GIT_WORK_TREE=tree)
    _make(tmp_path / "plain" / "sessions")
    assert (tmp_path / "plain" / "sessions" / ROOT).is_dir()


def test_with_a_repository_named_alone_the_work_tree_is_where_the_process_stands(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    _stand_in(monkeypatch, tree, GIT_DIR=other / ".git")
    with pytest.raises(InsideWorkTree):
        _make(tree / "sessions")
    _make(tmp_path / "plain" / "sessions")


def test_with_a_work_tree_named_alone_the_repository_is_the_one_the_process_stands_in(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _stand_in(monkeypatch, other, GIT_WORK_TREE=tree)
    with pytest.raises(InsideWorkTree):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_names_the_environment_gives_are_read_from_where_the_process_stands(tmp_path, monkeypatch):
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    tree.mkdir()
    _stand_in(monkeypatch, other, GIT_DIR=".git", GIT_WORK_TREE="../tree")
    with pytest.raises(InsideWorkTree):
        _make(tree / "sessions")
    assert list(tree.iterdir()) == []


def test_in_the_environment_git_gives_a_hook_a_cassette_outside_the_work_tree_is_made(tmp_path, monkeypatch):
    # Git gives a hook the work tree as `.` and runs it there.
    other, tree = _repository(tmp_path / "other"), tmp_path / "tree"
    (other / ".git" / "info").mkdir(exist_ok=True)
    (other / ".git" / "info" / "exclude").write_text("sessions/\n")
    _stand_in(monkeypatch, tree, GIT_DIR=other / ".git", GIT_WORK_TREE=".")
    for sessions in (tmp_path / "far" / "sessions", tree / "sessions"):
        _make(sessions)
        _make(sessions)
        assert (sessions / ROOT).is_dir()
    with pytest.raises(InsideWorkTree):
        _make(tree / "not-ignored")


# `GIT_COMMON_DIR` names where git reads the repository's `info/exclude` and configuration.

@pytest.mark.parametrize("named_as", ["an absolute path", "a path from where the process stands"])
def test_a_cassette_that_only_the_exclude_file_ignores_is_refused_when_git_reads_another(
    tmp_path, monkeypatch, named_as
):
    repo, other = _repository(tmp_path / "repo"), _repository(tmp_path / "other")
    (repo / ".git" / "info").mkdir(exist_ok=True)
    (repo / ".git" / "info" / "exclude").write_text("sessions/\n")
    common = other / ".git" if named_as == "an absolute path" else "../other/.git"
    _stand_in(monkeypatch, repo, GIT_COMMON_DIR=common)
    with pytest.raises(InsideWorkTree, match=WITH):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def test_a_cassette_that_the_work_tree_ignores_is_made_when_git_reads_another_exclude_file(tmp_path, monkeypatch):
    repo, other = _repository(tmp_path / "repo"), _repository(tmp_path / "other")
    (repo / ".gitignore").write_text("sessions/\n")
    _stand_in(monkeypatch, repo, GIT_COMMON_DIR=other / ".git")
    _make(repo / "sessions")
    _make(repo / "sessions")
    assert (repo / "sessions" / ROOT).is_dir()


def test_a_repository_with_no_work_tree_refuses_nothing(tmp_path, monkeypatch):
    subprocess.run(["git", "init", "--quiet", "--bare", str(tmp_path / "bare.git")], check=True)
    _stand_in(monkeypatch, tmp_path / "tree", GIT_DIR=tmp_path / "bare.git")
    _make(tmp_path / "tree" / "sessions")
    assert (tmp_path / "tree" / "sessions" / ROOT).is_dir()


def test_git_is_reported_missing_and_not_raised(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", str(tmp_path))
    assert cassette._git("version", directory=tmp_path) is None
    assert cassette._git("version") is None


def test_without_git_a_cassette_under_a_dot_git_is_refused_even_if_ignored(tmp_path, monkeypatch):
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    monkeypatch.setattr(cassette, "_git", lambda *arguments, **options: None)
    with pytest.raises(InsideWorkTree, match="git cannot be run"):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


def test_without_git_a_cassette_under_no_dot_git_is_made(tmp_path, monkeypatch):
    monkeypatch.setattr(cassette, "_git", lambda *arguments, **options: None)
    _make(tmp_path / "sessions")
    assert (tmp_path / "sessions" / ROOT).is_dir()


def test_a_cassette_is_refused_when_git_cannot_answer(tmp_path):
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / ".git").write_text("gitdir: /nowhere/at/all\n")
    with pytest.raises(InsideWorkTree, match="could not say"):
        _make(broken / "sessions")


def test_a_cassette_is_refused_when_what_git_says_is_not_utf_8(tmp_path, monkeypatch):
    # Git quotes the value of a variable it cannot read, and this value is a byte that is not UTF-8.
    repo = _repository(tmp_path / "repo")
    (repo / ".gitignore").write_text("sessions/\n")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", os.fsdecode(b"\xff"))
    with pytest.raises(InsideWorkTree, match="could not say"):
        _make(repo / "sessions")
    assert not (repo / "sessions").exists()


# ── One writer at a time ──────────────────────────────────────────────────

# Takes the cassette for writing in a process of its own. It leaves one file just before it
# asks for the lock, and another once it has it.
SECOND_WRITER = (
    "import fcntl, sys\n"
    "from halley_sdk.session.cassette import Cassette\n"
    "flock = fcntl.flock\n"
    "def asking(*arguments):\n"
    "    open(sys.argv[3], 'w').close()\n"
    "    flock(*arguments)\n"
    "fcntl.flock = asking\n"
    "with Cassette(sys.argv[1], sys.argv[2]).writing():\n"
    "    open(sys.argv[4], 'w').close()\n"
)


@pytest.fixture
def second_writer(tmp_path):
    """Start a second writer on a cassette, and come back once it is asking for the lock.

    Gives its process, and the file it leaves once it holds the lock.
    """
    started = []

    def start(sessions):
        sdk = Path(__file__).resolve().parents[1]
        asking, entered = tmp_path / "asking", tmp_path / "entered"
        process = subprocess.Popen(
            [sys.executable, "-c", SECOND_WRITER, str(sessions), ROOT, str(asking), str(entered)],
            env={**os.environ, "PYTHONPATH": str(sdk)},
        )
        started.append(process)
        deadline = time.monotonic() + 60
        while not asking.exists():
            assert process.poll() is None, "the second writer ended without asking for the lock"
            assert time.monotonic() < deadline, "the second writer did not get as far as the lock"
            time.sleep(0.01)
        return process, entered

    yield start
    for process in started:
        process.kill()
        process.wait()


def _held(directory) -> bool:
    """Whether a writer holds the cassette at `directory`. Asked without waiting.

    The probe asks for a shared lock, which it is given unless a writer holds the lock for
    itself alone.
    """
    probe = os.open(directory / ".lock", os.O_RDWR)
    try:
        fcntl.flock(probe, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(probe)
    return False


def test_a_writer_holds_the_cassette_for_the_length_of_its_block(tmp_path):
    with Cassette(tmp_path, ROOT).writing():
        assert _held(tmp_path / ROOT)
    assert not _held(tmp_path / ROOT)


def test_a_second_writer_waits_for_the_first(tmp_path, second_writer):
    with Cassette(tmp_path / "sessions", ROOT).writing():
        second, entered = second_writer(tmp_path / "sessions")
        with pytest.raises(subprocess.TimeoutExpired):
            second.wait(timeout=0.5)
        assert not entered.exists()
    assert second.wait(timeout=60) == 0
    assert entered.exists()


def test_the_cassette_is_free_again_after_a_writer_fails(tmp_path):
    with pytest.raises(RuntimeError):
        with Cassette(tmp_path, ROOT).writing():
            raise RuntimeError("the writer fails")
    assert not _held(tmp_path / ROOT)


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_the_file_that_is_locked_is_private_and_empty(tmp_path, umask, mask):
    umask(mask)
    with Cassette(tmp_path, ROOT).writing():
        pass
    assert _mode(tmp_path / ROOT / ".lock") == 0o600
    assert (tmp_path / ROOT / ".lock").read_bytes() == b""


def test_a_link_where_the_lock_file_would_be_is_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text("as it was")
    os.chmod(outside, 0o640)
    (tmp_path / ROOT).mkdir()
    (tmp_path / ROOT / ".lock").symlink_to(outside)
    with pytest.raises(OSError):
        with Cassette(tmp_path, ROOT).writing():
            pass
    assert (outside.read_text(), _mode(outside)) == ("as it was", 0o640)


# ── Files read from disk, stored by content ───────────────────────────────

MEMORY = b"Rules the agent was given.\n"
MEMORY_SHA256 = hashlib.sha256(MEMORY).hexdigest()


def _entries(directory) -> list:
    return sorted(path.name for path in directory.iterdir())


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_a_blob_is_stored_under_its_sha256_and_is_private(tmp_path, umask, mask):
    umask(mask)
    with Cassette(tmp_path, ROOT).writing() as writer:
        sha256 = writer.put_blob(io.BytesIO(MEMORY))
    blob = tmp_path / ROOT / "blobs" / "sha256" / MEMORY_SHA256[:2] / MEMORY_SHA256
    assert sha256 == MEMORY_SHA256
    assert blob == Cassette(tmp_path, ROOT).blob(MEMORY_SHA256)
    assert blob.read_bytes() == MEMORY
    assert _mode(blob) == 0o600
    assert _mode(blob.parent) == 0o700


def test_content_longer_than_one_read_is_stored_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(cassette, "_CHUNK", 4)
    with Cassette(tmp_path, ROOT).writing() as writer:
        sha256 = writer.put_blob(io.BytesIO(MEMORY))
    assert Cassette(tmp_path, ROOT).blob(sha256).read_bytes() == MEMORY


def test_content_with_nothing_in_it_is_stored(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        sha256 = writer.put_blob(io.BytesIO(b""))
    assert sha256 == hashlib.sha256(b"").hexdigest()
    assert Cassette(tmp_path, ROOT).blob(sha256).read_bytes() == b""


def test_content_the_cassette_holds_keeps_the_file_it_has(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        writer.put_blob(io.BytesIO(MEMORY))
        blob = Cassette(tmp_path, ROOT).blob(MEMORY_SHA256)
        before = os.stat(blob)
        assert writer.put_blob(io.BytesIO(MEMORY)) == MEMORY_SHA256
        after = os.stat(blob)
    assert (after.st_ino, after.st_mtime_ns, after.st_nlink) == (before.st_ino, before.st_mtime_ns, 1)
    assert _entries(blob.parent) == [MEMORY_SHA256]


def test_storing_a_blob_leaves_nothing_else_in_the_cassette(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        writer.put_blob(io.BytesIO(MEMORY))
    assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert _entries(tmp_path / ROOT / "blobs" / "sha256") == [MEMORY_SHA256[:2]]


@pytest.mark.parametrize("in_the_way", ["a directory", "a pipe", "a link to the same content", "a link to nothing"])
def test_something_else_under_a_blob_s_name_is_an_error(tmp_path, in_the_way):
    blob = Cassette(tmp_path, ROOT).blob(MEMORY_SHA256)
    blob.parent.mkdir(parents=True)
    if in_the_way == "a directory":
        blob.mkdir()
    elif in_the_way == "a pipe":
        os.mkfifo(blob)
    else:
        blob.symlink_to(tmp_path / "elsewhere")
        if in_the_way == "a link to the same content":
            (tmp_path / "elsewhere").write_bytes(MEMORY)
    with Cassette(tmp_path, ROOT).writing() as writer:
        with pytest.raises(FileExistsError):
            writer.put_blob(io.BytesIO(MEMORY))
    assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_a_source_that_fails_part_way_leaves_nothing(tmp_path):
    class Failing(io.BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError("the read fails")
            return super().read(4)

    with Cassette(tmp_path, ROOT).writing() as writer:
        with pytest.raises(OSError, match="the read fails"):
            writer.put_blob(Failing(MEMORY))
    assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert _entries(tmp_path / ROOT / "blobs" / "sha256") == []


@pytest.mark.parametrize("sha256", ["", "abc", MEMORY_SHA256.upper(), MEMORY_SHA256 + "0", "../" + MEMORY_SHA256[3:], None])
def test_only_a_sha256_names_a_blob(tmp_path, sha256):
    with pytest.raises(CassetteError):
        Cassette(tmp_path, ROOT).blob(sha256)


def test_the_copy_a_killed_writer_left_is_removed_by_the_next(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        writer.put_blob(io.BytesIO(MEMORY))
    (tmp_path / ROOT / ".tmp-left").write_bytes(b"half of a file")
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert Cassette(tmp_path, ROOT).blob(MEMORY_SHA256).read_bytes() == MEMORY


def test_a_writer_that_waits_leaves_the_copy_the_first_is_making(tmp_path, second_writer):
    making = tmp_path / "sessions" / ROOT / ".tmp-being-made"
    with Cassette(tmp_path / "sessions", ROOT).writing():
        making.write_bytes(b"half of a file")
        second, _ = second_writer(tmp_path / "sessions")
        with pytest.raises(subprocess.TimeoutExpired):
            second.wait(timeout=0.5)
        assert making.exists()
    assert second.wait(timeout=60) == 0
    assert not making.exists()


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_a_writer_gets_a_private_directory_to_work_in_that_is_gone_after(tmp_path, umask, mask):
    umask(mask)
    with Cassette(tmp_path, ROOT).writing() as writer:
        with writer.scratch() as scratch:
            assert scratch.parent == tmp_path / ROOT and scratch.name.startswith(".tmp-")
            assert _mode(scratch) == 0o700
            (scratch / "inner").mkdir()
            os.chmod(scratch / "inner", 0o700)
            (scratch / "inner" / "file").write_bytes(b"work")
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_the_directory_a_writer_worked_in_is_gone_after_a_failure_too(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        with pytest.raises(RuntimeError, match="the work failed"):
            with writer.scratch() as scratch:
                (scratch / "file").write_bytes(b"work")
                raise RuntimeError("the work failed")
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_the_directory_a_killed_writer_worked_in_is_removed_by_the_next(tmp_path):
    with Cassette(tmp_path, ROOT).writing() as writer:
        sha256 = writer.put_blob(io.BytesIO(MEMORY))
    left = tmp_path / ROOT / ".tmp-left"
    (left / "inner").mkdir(parents=True)
    # A file in it can be another name of a file the cassette keeps. That file stays.
    os.link(Cassette(tmp_path, ROOT).blob(sha256), left / "inner" / "linked")
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert Cassette(tmp_path, ROOT).blob(MEMORY_SHA256).read_bytes() == MEMORY


@pytest.mark.parametrize("mode", [0o000, 0o300, 0o500, 0o600])
def test_a_directory_a_killed_writer_left_that_its_owner_cannot_use_is_removed_by_the_next(tmp_path, mode):
    with Cassette(tmp_path, ROOT).writing() as writer:
        sha256 = writer.put_blob(io.BytesIO(MEMORY))
    left = tmp_path / ROOT / ".tmp-left"
    (left / "inner" / "deeper").mkdir(parents=True)
    os.link(Cassette(tmp_path, ROOT).blob(sha256), left / "inner" / "linked")
    # A link in it to a directory outside is removed, and what it leads to stays.
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"not the cassette's")
    os.chmod(outside, 0o755)
    (left / "inner" / "out").symlink_to(outside)
    for directory in (left / "inner" / "deeper", left / "inner", left):
        os.chmod(directory, mode)
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert (outside / "file").read_bytes() == b"not the cassette's"
    assert _mode(outside) == 0o755
    assert Cassette(tmp_path, ROOT).blob(MEMORY_SHA256).read_bytes() == MEMORY
    assert _mode(Cassette(tmp_path, ROOT).blob(MEMORY_SHA256)) == 0o600


def test_removing_a_directory_that_its_owner_cannot_use_sets_no_mode_outside_it(tmp_path, monkeypatch):
    with Cassette(tmp_path, ROOT).writing():
        pass
    left = tmp_path / ROOT / ".tmp-left"
    (left / "inner").mkdir(parents=True)
    os.chmod(left / "inner", 0o000)
    os.chmod(left, 0o000)
    chmod = os.chmod
    given = []

    def noting(path, *arguments, **more):
        given.append(str(path))
        return chmod(path, *arguments, **more)

    monkeypatch.setattr(os, "chmod", noting)
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    monkeypatch.setattr(os, "chmod", chmod)
    assert sorted(set(given)) == [str(left), str(left / "inner")]


@pytest.mark.parametrize("mode", [0o000, 0o300, 0o500, 0o600])
def test_a_directory_in_the_writer_s_own_that_its_owner_cannot_use_is_removed_with_it(tmp_path, mode):
    with Cassette(tmp_path, ROOT).writing() as writer:
        with writer.scratch() as scratch:
            (scratch / "inner" / "deeper").mkdir(parents=True)
            (scratch / "inner" / "file").write_bytes(b"work")
            (scratch / "inner" / "deeper" / "file").write_bytes(b"work")
            os.chmod(scratch / "inner" / "deeper", mode)
            os.chmod(scratch / "inner", mode)
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_a_link_put_where_the_writer_s_own_directory_was_is_removed_and_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"not the cassette's")
    os.chmod(outside, 0o755)
    with Cassette(tmp_path, ROOT).writing() as writer:
        with writer.scratch() as scratch:
            scratch.rmdir()
            scratch.symlink_to(outside)
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert (outside / "file").read_bytes() == b"not the cassette's"
    assert _mode(outside) == 0o755


@pytest.mark.parametrize("there", ["a link to a directory", "a link to nothing", "a fifo", "a file"])
def test_what_stands_where_the_directory_was_is_removed_and_neither_followed_nor_opened(tmp_path, there):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"not the cassette's")
    os.chmod(outside, 0o755)
    was = tmp_path / "was-a-directory"
    if there == "a link to a directory":
        was.symlink_to(outside)
    elif there == "a link to nothing":
        was.symlink_to(tmp_path / "nothing")
    elif there == "a fifo":
        # Opened to be read, a fifo that nothing writes to is waited on for ever.
        os.mkfifo(was)
    else:
        was.write_bytes(b"work")
    cassette._remove_tree(was)
    assert not os.path.lexists(was)
    assert (outside / "file").read_bytes() == b"not the cassette's"
    assert _mode(outside) == 0o755


def test_a_directory_that_cannot_be_removed_is_tried_once_more_and_then_the_writer_says_why(tmp_path, monkeypatch):
    with Cassette(tmp_path, ROOT).writing():
        pass
    left = tmp_path / ROOT / ".tmp-left"
    (left / "stuck").mkdir(parents=True)
    rmdir = os.rmdir
    tries = []

    def cannot(path, *arguments, **more):
        if os.path.basename(path) != "stuck":
            return rmdir(path, *arguments, **more)
        tries.append(path)
        raise PermissionError(1, "the directory cannot be removed", str(path))

    # `shutil.rmtree` calls `os.rmdir`, so the name is replaced in `os` itself.
    monkeypatch.setattr(os, "rmdir", cannot)
    with pytest.raises(PermissionError, match="the directory cannot be removed"):
        with Cassette(tmp_path, ROOT).writing():
            pass
    monkeypatch.setattr(os, "rmdir", rmdir)
    assert len(tries) == 2
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_a_file_that_cannot_be_removed_is_tried_once_more_and_then_the_writer_says_why(tmp_path, monkeypatch):
    with Cassette(tmp_path, ROOT).writing():
        pass
    left = tmp_path / ROOT / ".tmp-left"
    left.mkdir()
    (left / "stuck").write_bytes(b"work")
    unlink = os.unlink
    tries = []

    def cannot(path, *arguments, **more):
        if os.path.basename(path) != "stuck":
            return unlink(path, *arguments, **more)
        tries.append(path)
        raise PermissionError(1, "the file cannot be removed", str(path))

    # `shutil.rmtree` calls `os.unlink`, so the name is replaced in `os` itself.
    monkeypatch.setattr(os, "unlink", cannot)
    with pytest.raises(PermissionError, match="the file cannot be removed"):
        with Cassette(tmp_path, ROOT).writing():
            pass
    monkeypatch.setattr(os, "unlink", unlink)
    # `rmtree` names the file in its directory; the one more try names it by its path.
    assert tries.count(str(left / "stuck")) == 1
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def _calls_nested() -> int:
    """How many calls deep the caller is."""
    frame, depth = sys._getframe(1), 0
    while frame is not None:
        frame, depth = frame.f_back, depth + 1
    return depth


@pytest.fixture
def few_calls_may_nest():
    """Let Python nest 60 calls more than the test is in, so a tree need not be deep to be too deep."""
    limit = sys.getrecursionlimit()

    def lower():
        sys.setrecursionlimit(_calls_nested() + 60)

    yield lower
    sys.setrecursionlimit(limit)


def _a_tree_100_directories_deep(top):
    path = str(top)
    for _ in range(100):
        path = os.path.join(path, "d")
        os.mkdir(path)
    Path(path, "file").write_bytes(b"work")


# From Python 3.12.4 `shutil.rmtree` goes through a tree with no call for each level of it.
RMTREE_NESTS_CALLS = sys.version_info < (3, 12, 4)


@pytest.mark.skipif(RMTREE_NESTS_CALLS, reason="before Python 3.12.4 shutil.rmtree calls itself for each level")
def test_a_tree_deeper_than_calls_may_nest_is_removed(tmp_path, few_calls_may_nest):
    with Cassette(tmp_path, ROOT).writing() as writer:
        few_calls_may_nest()
        with writer.scratch() as scratch:
            _a_tree_100_directories_deep(scratch)
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    left = tmp_path / ROOT / ".tmp-left"
    left.mkdir()
    _a_tree_100_directories_deep(left)
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


@pytest.mark.skipif(not RMTREE_NESTS_CALLS, reason="from Python 3.12.4 shutil.rmtree has no call for each level")
def test_where_rmtree_cannot_go_as_deep_as_the_tree_the_work_stands_and_the_next_writer_says_why(
    tmp_path, few_calls_may_nest
):
    with Cassette(tmp_path, ROOT).writing() as writer:
        few_calls_may_nest()
        with writer.scratch() as scratch:
            _a_tree_100_directories_deep(scratch)
            done = "the work was done"
        assert done == "the work was done" and scratch.is_dir()
    with pytest.raises(CassetteError, match="more calls, one inside another, than Python lets nest") as raised:
        with Cassette(tmp_path, ROOT).writing():
            pass
    assert str(scratch) in str(raised.value)


def test_an_interrupt_while_the_directory_is_removed_is_not_kept_back(tmp_path, monkeypatch):
    def interrupted(directory):
        raise KeyboardInterrupt

    remove = cassette._remove_tree
    with Cassette(tmp_path, ROOT).writing() as writer:
        monkeypatch.setattr(cassette, "_remove_tree", interrupted)
        with pytest.raises(KeyboardInterrupt):
            with writer.scratch():
                pass
        monkeypatch.setattr(cassette, "_remove_tree", remove)


@pytest.mark.parametrize("error", [OSError("the directory cannot be removed"), RuntimeError("the removal failed")])
def test_a_directory_that_cannot_be_removed_does_not_change_what_the_work_did_or_raised(tmp_path, monkeypatch, error):
    def cannot(directory):
        raise error

    remove = cassette._remove_tree
    with Cassette(tmp_path, ROOT).writing() as writer:
        monkeypatch.setattr(cassette, "_remove_tree", cannot)
        with writer.scratch() as scratch:
            done = "the work was done"
        assert done == "the work was done" and scratch.is_dir()
        with pytest.raises(RuntimeError, match="the work failed"):
            with writer.scratch():
                raise RuntimeError("the work failed")
        monkeypatch.setattr(cassette, "_remove_tree", remove)
    # The next writer removes what was left.
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]


def test_a_link_a_killed_writer_left_is_removed_and_not_followed(tmp_path):
    with Cassette(tmp_path, ROOT).writing():
        pass
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"not the cassette's")
    (tmp_path / ROOT / ".tmp-left").symlink_to(outside)
    with Cassette(tmp_path, ROOT).writing():
        assert _entries(tmp_path / ROOT) == [".lock", "blobs", "raw"]
    assert (outside / "file").read_bytes() == b"not the cassette's"


# ── A file of the harness that only grows ─────────────────────────────────

FORK = "5e1d0c9b-7a6f-4e3d-8c2b-1a0f9e8d7c6b"
TURN_1 = b'{"turn": 1, "prompt": "hello"}\n'
TURN_2 = b'{"turn": 2, "prompt": "and then"}\n'


@pytest.fixture
def log(tmp_path):
    """A log as a harness keeps it, outside the cassette, holding one turn."""
    log = tmp_path / "harness" / "log.jsonl"
    log.parent.mkdir()
    log.write_bytes(TURN_1)
    return log


def _add(tmp_path, log, name="log.jsonl", session_id=ROOT):
    with Cassette(tmp_path / "sessions", ROOT).writing() as writer:
        return writer.add_growing(session_id, name, log)


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_a_file_is_copied_the_first_time_and_is_private(tmp_path, log, umask, mask):
    umask(mask)
    added = _add(tmp_path, log, name="runs/1/log.jsonl")
    copy = tmp_path / "sessions" / ROOT / "raw" / ROOT / "grows" / "runs" / "1" / "log.jsonl"
    assert added == Added("runs/1/log.jsonl", cassette.COPIED, len(TURN_1))
    assert copy == Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "runs/1/log.jsonl")
    assert copy.read_bytes() == TURN_1
    assert _mode(copy) == 0o600
    raw = tmp_path / "sessions" / ROOT / "raw"
    assert {_mode(path) for path in (raw / ROOT, raw / ROOT / "grows", copy.parent.parent, copy.parent)} == {0o700}


def test_the_copy_gains_what_the_file_has_gained(tmp_path, log):
    _add(tmp_path, log)
    with open(log, "ab") as harness:
        harness.write(TURN_2)
    assert _add(tmp_path, log) == Added("log.jsonl", cassette.GREW, len(TURN_2))
    assert Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "log.jsonl").read_bytes() == TURN_1 + TURN_2


def test_a_file_that_has_gained_nothing_adds_nothing(tmp_path, log):
    _add(tmp_path, log)
    assert _add(tmp_path, log) == Added("log.jsonl", cassette.UNCHANGED, 0)
    assert Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "log.jsonl").read_bytes() == TURN_1


def test_a_copy_that_was_cut_short_is_completed(tmp_path, log):
    # A writer killed part-way through leaves the beginning of the file.
    _add(tmp_path, log)
    copy = Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "log.jsonl")
    with open(copy, "r+b") as cut:
        cut.truncate(5)
    assert _add(tmp_path, log) == Added("log.jsonl", cassette.GREW, len(TURN_1) - 5)
    assert copy.read_bytes() == TURN_1


@pytest.mark.parametrize(
    "now",
    [TURN_1[:-4], b"X" + TURN_1[1:], b"X" + TURN_1[1:] + TURN_2, TURN_1[:-1] + b"X" + TURN_2, b""],
    ids=["shorter", "changed", "changed-and-longer", "changed-at-its-end", "emptied"],
)
def test_a_file_that_no_longer_begins_with_the_copy_leaves_the_copy_as_it_was(tmp_path, log, now):
    _add(tmp_path, log)
    log.write_bytes(now)
    assert _add(tmp_path, log) == Added("log.jsonl", cassette.DIVERGED, 0)
    assert Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "log.jsonl").read_bytes() == TURN_1


def test_a_file_longer_than_one_read_is_compared_and_added_to_whole(tmp_path, log, monkeypatch):
    monkeypatch.setattr(cassette, "_CHUNK", 4)
    _add(tmp_path, log)
    with open(log, "ab") as harness:
        harness.write(TURN_2)
    assert _add(tmp_path, log) == Added("log.jsonl", cassette.GREW, len(TURN_2))
    log.write_bytes(TURN_1[:-1] + b"X" + TURN_2)
    assert _add(tmp_path, log).outcome == cassette.DIVERGED
    assert Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "log.jsonl").read_bytes() == TURN_1 + TURN_2


@pytest.mark.parametrize("name", ["runs/./log.jsonl", "runs//log.jsonl", "./runs/log.jsonl", "runs/log.jsonl/"])
def test_a_name_is_given_back_as_it_is_stored(tmp_path, log, name):
    assert _add(tmp_path, log, name=name) == Added("runs/log.jsonl", cassette.COPIED, len(TURN_1))
    assert Cassette(tmp_path / "sessions", ROOT).growing(ROOT, "runs/log.jsonl").read_bytes() == TURN_1


def test_each_session_of_a_cassette_has_its_own_files(tmp_path, log):
    _add(tmp_path, log)
    log.write_bytes(TURN_2)
    assert _add(tmp_path, log, session_id=FORK).outcome == cassette.COPIED
    raw = tmp_path / "sessions" / ROOT / "raw"
    assert (raw / ROOT / "grows" / "log.jsonl").read_bytes() == TURN_1
    assert (raw / FORK / "grows" / "log.jsonl").read_bytes() == TURN_2


@pytest.mark.parametrize("name", ["", ".", "..", "/etc/passwd", "../log.jsonl", "runs/../../log.jsonl", "a\x00b", None])
def test_a_name_that_could_lead_out_of_the_session_is_refused(tmp_path, log, name):
    with pytest.raises(CassetteError):
        _add(tmp_path, log, name=name)
    assert _entries(tmp_path / "sessions" / ROOT / "raw") == []


def test_a_session_id_that_is_not_plain_is_refused_for_a_file_too(tmp_path, log):
    with pytest.raises(CassetteError):
        _add(tmp_path, log, session_id="../" + ROOT)
    assert _entries(tmp_path / "sessions" / ROOT / "raw") == []


def test_a_file_that_is_not_there_adds_nothing(tmp_path, log):
    with pytest.raises(FileNotFoundError):
        _add(tmp_path, log.with_name("missing.jsonl"))
    assert _entries(tmp_path / "sessions" / ROOT / "raw") == []


# ── A file the harness rewrites ───────────────────────────────────────────

SETTINGS_1 = b'{"model": "one"}\n'
SETTINGS_2 = b'{"model": "two", "title": "a session"}\n'
SHA_1 = hashlib.sha256(SETTINGS_1).hexdigest()
SHA_2 = hashlib.sha256(SETTINGS_2).hexdigest()


@pytest.fixture
def settings(tmp_path):
    """A file as a harness keeps it, outside the cassette, which the harness writes anew."""
    settings = tmp_path / "harness" / "settings.json"
    settings.parent.mkdir()
    settings.write_bytes(SETTINGS_1)
    return settings


def _keep(tmp_path, settings, name="settings.json", session_id=ROOT):
    with Cassette(tmp_path / "sessions", ROOT).writing() as writer:
        return writer.add_rewritten(session_id, name, settings)


def _versions(tmp_path, name="settings.json") -> list:
    return [path.name for path in Cassette(tmp_path / "sessions", ROOT).versions(ROOT, name)]


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_a_rewritten_file_is_kept_as_its_first_version_and_is_private(tmp_path, settings, umask, mask):
    umask(mask)
    assert _keep(tmp_path, settings, name="state/settings.json") == Added(
        "state/settings.json", cassette.COPIED, len(SETTINGS_1)
    )
    directory = tmp_path / "sessions" / ROOT / "raw" / ROOT / "rewritten" / "state" / "settings.json"
    assert directory == Cassette(tmp_path / "sessions", ROOT).rewritten(ROOT, "state/settings.json")
    assert _entries(directory) == [f"000001-{SHA_1}"]
    version = directory / f"000001-{SHA_1}"
    assert version.read_bytes() == SETTINGS_1
    assert _mode(version) == 0o600
    assert {_mode(path) for path in (directory, directory.parent, directory.parent.parent)} == {0o700}


def test_a_file_that_is_as_its_newest_version_has_it_adds_nothing(tmp_path, settings):
    _keep(tmp_path, settings)
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.UNCHANGED, 0)
    assert _versions(tmp_path) == [f"000001-{SHA_1}"]


def test_a_changed_file_is_kept_as_the_next_version_and_the_one_before_stays(tmp_path, settings):
    _keep(tmp_path, settings)
    settings.write_bytes(SETTINGS_2)
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.NEW_VERSION, len(SETTINGS_2))
    assert _versions(tmp_path) == [f"000001-{SHA_1}", f"000002-{SHA_2}"]
    first, second = Cassette(tmp_path / "sessions", ROOT).versions(ROOT, "settings.json")
    assert (first.read_bytes(), second.read_bytes()) == (SETTINGS_1, SETTINGS_2)


def test_a_file_changed_back_is_a_version_of_its_own(tmp_path, settings):
    _keep(tmp_path, settings)
    settings.write_bytes(SETTINGS_2)
    _keep(tmp_path, settings)
    settings.write_bytes(SETTINGS_1)
    assert _keep(tmp_path, settings).outcome == cassette.NEW_VERSION
    assert _versions(tmp_path) == [f"000001-{SHA_1}", f"000002-{SHA_2}", f"000003-{SHA_1}"]


def test_versions_are_in_the_order_of_their_numbers_past_six_digits(tmp_path, settings):
    directory = Cassette(tmp_path / "sessions", ROOT).rewritten(ROOT, "settings.json")
    directory.mkdir(parents=True)
    (directory / f"999999-{SHA_2}").write_bytes(SETTINGS_2)
    assert _keep(tmp_path, settings).outcome == cassette.NEW_VERSION
    assert _versions(tmp_path) == [f"999999-{SHA_2}", f"1000000-{SHA_1}"]


def test_a_file_that_is_not_a_version_is_not_listed_as_one(tmp_path, settings):
    _keep(tmp_path, settings)
    directory = Cassette(tmp_path / "sessions", ROOT).rewritten(ROOT, "settings.json")
    arabic_indic_two = "\u0660\u0660\u0660\u0660\u0660\u0662"
    for stray in ("notes", f"000002-{SHA_2[:-1]}", f"2-{SHA_2}", f"000002-{SHA_2}.bak", f"{arabic_indic_two}-{SHA_2}"):
        (directory / stray).write_bytes(b"")
    (directory / f"000003-{SHA_2}").mkdir()
    (directory / f"000004-{SHA_2}").symlink_to(directory / "notes")
    assert _versions(tmp_path) == [f"000001-{SHA_1}"]


def test_a_rewritten_file_s_name_is_given_back_as_it_is_stored(tmp_path, settings):
    assert _keep(tmp_path, settings, name="state/./settings.json").name == "state/settings.json"
    assert _versions(tmp_path, name="state/settings.json") == [f"000001-{SHA_1}"]


def test_a_file_never_kept_has_no_versions(tmp_path):
    assert Cassette(tmp_path / "sessions", ROOT).versions(ROOT, "settings.json") == []


def test_keeping_a_version_leaves_nothing_else_in_the_cassette(tmp_path, settings):
    _keep(tmp_path, settings)
    _keep(tmp_path, settings)
    assert _entries(tmp_path / "sessions" / ROOT) == [".lock", "blobs", "raw"]


@pytest.mark.parametrize("name", ["", "..", "/etc/passwd", "../settings.json", None])
def test_a_rewritten_file_with_a_name_that_could_lead_out_is_refused(tmp_path, settings, name):
    with pytest.raises(CassetteError):
        _keep(tmp_path, settings, name=name)
    assert _entries(tmp_path / "sessions" / ROOT) == [".lock", "blobs", "raw"]
    assert _entries(tmp_path / "sessions" / ROOT / "raw") == []


def test_a_rewritten_file_that_is_not_there_adds_nothing(tmp_path, settings):
    with pytest.raises(FileNotFoundError):
        _keep(tmp_path, settings.with_name("missing.json"))
    assert _entries(tmp_path / "sessions" / ROOT / "raw") == []


# ── A file caught while the harness writes it ─────────────────────────────

# The pause as the module has it, before `no_wait` takes it away.
PAUSE = cassette._PAUSE


@pytest.fixture(autouse=True)
def no_wait(monkeypatch):
    """The pause between two readings of a file takes no time in these tests."""
    monkeypatch.setattr(cassette, "_PAUSE", 0)


@pytest.fixture
def during_the_pause(monkeypatch):
    """Have something happen during the pause between two readings: each time, the next of `events`."""

    def arrange(*events) -> None:
        left = list(events)
        monkeypatch.setattr(cassette, "_pause", lambda: left.pop(0)() if left else None)

    return arrange


def _write(path, content):
    """The harness writing `path` anew, in place."""
    return lambda: path.write_bytes(content)


def test_a_file_written_between_two_readings_is_read_again_and_kept_whole(tmp_path, settings, during_the_pause):
    during_the_pause(_write(settings, b"first\n"), _write(settings, b"second\n"))
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.COPIED, len(b"second\n"))
    assert _versions(tmp_path) == [f"000001-{hashlib.sha256(b'second' + bytes([10])).hexdigest()}"]
    assert _entries(tmp_path / "sessions" / ROOT) == [".lock", "blobs", "raw"]


def test_a_file_written_between_the_readings_of_every_try_is_not_kept(tmp_path, settings, during_the_pause):
    _keep(tmp_path, settings)
    settings.write_bytes(SETTINGS_2)
    during_the_pause(_write(settings, b"first\n"), _write(settings, b"second\n"), _write(settings, b"third\n"))
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.UNSETTLED, 0)
    assert _versions(tmp_path) == [f"000001-{SHA_1}"]
    assert _entries(tmp_path / "sessions" / ROOT) == [".lock", "blobs", "raw"]


def test_a_file_left_alone_after_that_is_kept_by_the_next_run(tmp_path, settings, during_the_pause):
    during_the_pause(_write(settings, b"first\n"), _write(settings, b"second\n"), _write(settings, b"third\n"))
    assert _keep(tmp_path, settings).outcome == cassette.UNSETTLED
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.COPIED, len(b"third\n"))
    assert [path.read_bytes() for path in Cassette(tmp_path / "sessions", ROOT).versions(ROOT, "settings.json")] == [b"third\n"]


def test_a_file_that_is_as_its_newest_version_has_it_is_not_read_a_second_time(tmp_path, settings, during_the_pause):
    _keep(tmp_path, settings)

    def paused():
        raise AssertionError("the file was read a second time")

    during_the_pause(paused)
    assert _keep(tmp_path, settings) == Added("settings.json", cassette.UNCHANGED, 0)


def test_a_file_gone_before_the_second_reading_leaves_nothing(tmp_path, settings, during_the_pause):
    during_the_pause(settings.unlink)
    with pytest.raises(FileNotFoundError):
        _keep(tmp_path, settings)
    assert _entries(tmp_path / "sessions" / ROOT) == [".lock", "blobs", "raw"]
    assert _versions(tmp_path) == []


def test_two_readings_are_a_twentieth_of_a_second_apart_or_more():
    assert PAUSE >= 0.05


def test_the_pause_is_a_wait(monkeypatch):
    waits = []
    monkeypatch.setattr(cassette, "_PAUSE", 0.25)
    monkeypatch.setattr(cassette, "sleep", waits.append)
    cassette._pause()
    assert waits == [0.25]


# ── What a cassette holds ─────────────────────────────────────────────────


def _beside(log):
    """A file the harness writes anew, beside its log."""
    settings = log.with_name("settings.json")
    settings.write_bytes(SETTINGS_1)
    return settings


def test_a_cassette_that_holds_nothing_lists_nothing(tmp_path):
    held = Cassette(tmp_path / "sessions", ROOT)
    assert (held.sessions(), held.growing_names(ROOT), held.rewritten_names(ROOT)) == ([], [], [])
    _make(tmp_path / "sessions")
    assert (held.sessions(), held.growing_names(ROOT), held.rewritten_names(ROOT)) == ([], [], [])


def test_the_sessions_a_cassette_holds_files_of_are_listed_in_the_order_of_their_ids(tmp_path, log):
    _keep(tmp_path, _beside(log), session_id=FORK)
    _add(tmp_path, log)
    assert Cassette(tmp_path / "sessions", ROOT).sessions() == [ROOT, FORK]
    # A directory gives its entries in an order of its own. With eight sessions, that order
    # is the order of the ids once in 40,320 times.
    more = ["c3", "a1", "f6", "b2", "e5", "d4"]
    for session_id in more:
        _add(tmp_path, log, session_id=session_id)
    assert Cassette(tmp_path / "sessions", ROOT).sessions() == sorted([ROOT, FORK] + more)


def test_what_is_under_raw_and_is_not_a_session_s_directory_is_not_listed(tmp_path, log):
    _add(tmp_path, log)
    raw = tmp_path / "sessions" / ROOT / "raw"
    (raw / "notes").write_bytes(b"")
    (raw / ".hidden").mkdir()
    (raw / "linked").symlink_to(raw / ROOT)
    assert Cassette(tmp_path / "sessions", ROOT).sessions() == [ROOT]


def test_the_files_of_a_session_are_listed_by_kind_under_the_names_they_were_added_by(tmp_path, log):
    settings = _beside(log)
    for name in ("log.jsonl", "runs/2/log.jsonl", "runs/1/log.jsonl", ".hidden"):
        _add(tmp_path, log, name=name)
    for name in ("state/settings.json", "settings.json"):
        _keep(tmp_path, settings, name=name)
    _add(tmp_path, log, name="other.jsonl", session_id=FORK)
    held = Cassette(tmp_path / "sessions", ROOT)
    assert held.growing_names(ROOT) == [".hidden", "log.jsonl", "runs/1/log.jsonl", "runs/2/log.jsonl"]
    assert held.rewritten_names(ROOT) == ["settings.json", "state/settings.json"]
    assert (held.growing_names(FORK), held.rewritten_names(FORK)) == (["other.jsonl"], [])
    for name in held.growing_names(ROOT):
        assert held.growing(ROOT, name).read_bytes() == TURN_1
    for name in held.rewritten_names(ROOT):
        assert [path.read_bytes() for path in held.versions(ROOT, name)] == [SETTINGS_1]


def test_a_rewritten_file_is_listed_once_however_many_versions_it_has(tmp_path, settings):
    _keep(tmp_path, settings)
    settings.write_bytes(SETTINGS_2)
    _keep(tmp_path, settings)
    assert Cassette(tmp_path / "sessions", ROOT).rewritten_names(ROOT) == ["settings.json"]


def test_a_rewritten_file_with_no_version_is_not_listed(tmp_path, settings):
    _keep(tmp_path, settings)
    held = Cassette(tmp_path / "sessions", ROOT)
    top = held.rewritten(ROOT, "settings.json").parent
    (top / "empty.json").mkdir()
    (top / "stray.json").mkdir()
    (top / "stray.json" / "notes").write_bytes(b"")
    (top / f"000001-{SHA_1}").write_bytes(SETTINGS_1)
    assert held.rewritten_names(ROOT) == ["settings.json"]


def test_a_link_among_a_session_s_files_is_not_listed_and_not_followed(tmp_path, log):
    _add(tmp_path, log)
    _keep(tmp_path, _beside(log))
    held = Cassette(tmp_path / "sessions", ROOT)
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    (outside / "file").write_bytes(b"not the session's")
    (outside / "inner" / f"000001-{SHA_1}").write_bytes(SETTINGS_1)
    grows, rewritten = held.growing(ROOT, "log.jsonl").parent, held.rewritten(ROOT, "settings.json").parent
    (grows / "linked.jsonl").symlink_to(outside / "file")
    (grows / "linked").symlink_to(outside)
    (rewritten / "linked").symlink_to(outside)
    (rewritten / "settings.json" / f"000002-{SHA_2}").symlink_to(outside / "file")
    assert held.growing_names(ROOT) == ["log.jsonl"]
    assert held.rewritten_names(ROOT) == ["settings.json"]


@pytest.mark.parametrize("linked", ["grows", "rewritten", "the session's directory"])
def test_a_link_where_a_directory_of_a_session_s_files_would_be_lists_nothing(tmp_path, log, linked):
    _add(tmp_path, log)
    _keep(tmp_path, _beside(log))
    held = Cassette(tmp_path / "sessions", ROOT)
    session = held.growing(ROOT, "log.jsonl").parent.parent
    # Outside the cassette: a directory laid out as a session's is, with files of its own.
    outside = tmp_path / "outside"
    (outside / "grows").mkdir(parents=True)
    (outside / "grows" / "theirs.jsonl").write_bytes(b"not the session's")
    (outside / "rewritten" / "theirs.json").mkdir(parents=True)
    (outside / "rewritten" / "theirs.json" / f"000001-{SHA_1}").write_bytes(SETTINGS_1)
    if linked == "the session's directory":
        (session.parent / FORK).symlink_to(outside)
        assert (held.growing_names(FORK), held.rewritten_names(FORK)) == ([], [])
    else:
        (session / linked).rename(session / "moved")
        (session / linked).symlink_to(outside / linked)
        listed = {"grows": held.growing_names, "rewritten": held.rewritten_names}[linked]
        assert listed(ROOT) == []
    assert (outside / "grows" / "theirs.jsonl").stat().st_nlink == 1


def test_a_session_id_that_is_not_plain_is_refused_for_a_listing_too(tmp_path):
    held = Cassette(tmp_path / "sessions", ROOT)
    with pytest.raises(CassetteError):
        held.growing_names("../" + ROOT)
    with pytest.raises(CassetteError):
        held.rewritten_names("../" + ROOT)
