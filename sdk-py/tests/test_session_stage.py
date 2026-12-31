"""A session's files, laid out as the harness keeps them, for an adapter to read.

Every file a test adds is written by the test. No recorded session is read.
"""

import hashlib
import os
import stat

import pytest

from halley_sdk.session import cassette
from halley_sdk.session.cassette import Cassette, CassetteError
from halley_sdk.session.stage import StageError, stage

ROOT = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"
FORK = "5e1d0c9b-7a6f-4e3d-8c2b-1a0f9e8d7c6b"
TURN_1 = b'{"turn": 1, "prompt": "hello"}\n'
TURN_2 = b'{"turn": 2, "prompt": "and then"}\n'
SETTINGS_1 = b'{"model": "one"}\n'
SETTINGS_2 = b'{"model": "two", "title": "a session"}\n'
SHA_1 = hashlib.sha256(SETTINGS_1).hexdigest()
SHA_2 = hashlib.sha256(SETTINGS_2).hexdigest()


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A home of the test's own, and an environment that names no directory and no repository."""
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
    monkeypatch.setattr(cassette, "_PAUSE", 0)
    return home


@pytest.fixture
def umask():
    """Set the umask for one test, and put the old one back after it."""
    old = os.umask(0o022)

    def set_umask(mask: int) -> None:
        os.umask(mask)

    yield set_umask
    os.umask(old)


@pytest.fixture
def harness(tmp_path):
    """Where a harness keeps a session's files, outside the cassette. A test writes them."""
    harness = tmp_path / "harness"
    harness.mkdir()

    def write(name: str, content: bytes):
        (harness / name).write_bytes(content)
        return harness / name

    return write


@pytest.fixture
def held(tmp_path):
    return Cassette(tmp_path / "sessions", ROOT)


def _tree(directory) -> dict:
    """Every file under `directory`, by its name there, with what it holds."""
    return {
        str(path.relative_to(directory)): path.read_bytes() for path in sorted(directory.rglob("*")) if path.is_file()
    }


def test_each_file_is_staged_under_the_name_it_has_in_its_session(held, harness):
    log, settings = harness("log.jsonl", TURN_1), harness("settings.json", SETTINGS_1)
    with held.writing() as writer:
        writer.add_growing(ROOT, "log.jsonl", log)
        writer.add_growing(ROOT, "runs/1.jsonl", harness("run", TURN_2))
        writer.add_rewritten(ROOT, "settings.json", settings)
        writer.add_rewritten(ROOT, "state/mode.json", harness("mode", b"{}\n"))
        with writer.scratch() as scratch:
            stage(held, ROOT, scratch / "staged")
            assert _tree(scratch / "staged") == {
                "log.jsonl": TURN_1,
                "runs/1.jsonl": TURN_2,
                "settings.json": SETTINGS_1,
                "state/mode.json": b"{}\n",
            }


def test_a_rewritten_file_is_staged_as_its_newest_version_and_the_version_is_said(held, harness):
    settings = harness("settings.json", SETTINGS_1)
    with held.writing() as writer:
        writer.add_rewritten(ROOT, "settings.json", settings)
        settings.write_bytes(SETTINGS_2)
        writer.add_rewritten(ROOT, "settings.json", settings)
        settings.write_bytes(SETTINGS_1)
        writer.add_rewritten(ROOT, "settings.json", settings)
        writer.add_rewritten(ROOT, "state/mode.json", harness("mode", SETTINGS_2))
        with writer.scratch() as scratch:
            staged = stage(held, ROOT, scratch / "staged")
            assert (scratch / "staged" / "settings.json").read_bytes() == SETTINGS_1
    assert staged == {
        "settings.json": {"number": 3, "sha256": SHA_1},
        "state/mode.json": {"number": 1, "sha256": SHA_2},
    }


def test_a_session_with_no_rewritten_file_has_no_version_to_say(held, harness):
    with held.writing() as writer:
        writer.add_growing(ROOT, "log.jsonl", harness("log.jsonl", TURN_1))
        with writer.scratch() as scratch:
            assert stage(held, ROOT, scratch / "staged") == {}


def test_only_the_files_of_the_session_asked_for_are_staged(held, harness):
    with held.writing() as writer:
        writer.add_growing(ROOT, "log.jsonl", harness("log.jsonl", TURN_1))
        writer.add_growing(FORK, "log.jsonl", harness("fork.jsonl", TURN_2))
        writer.add_rewritten(FORK, "settings.json", harness("settings.json", SETTINGS_1))
        with writer.scratch() as scratch:
            assert stage(held, ROOT, scratch / "root") == {}
            stage(held, FORK, scratch / "fork")
            assert _tree(scratch / "root") == {"log.jsonl": TURN_1}
            assert _tree(scratch / "fork") == {"log.jsonl": TURN_2, "settings.json": SETTINGS_1}


def test_a_staged_file_is_the_kept_file_and_not_a_copy_or_a_link_to_follow(held, harness):
    with held.writing() as writer:
        writer.add_growing(ROOT, "log.jsonl", harness("log.jsonl", TURN_1))
        writer.add_rewritten(ROOT, "settings.json", harness("settings.json", SETTINGS_1))
        with writer.scratch() as scratch:
            stage(held, ROOT, scratch / "staged")
            for staged, kept in (
                (scratch / "staged" / "log.jsonl", held.growing(ROOT, "log.jsonl")),
                (scratch / "staged" / "settings.json", held.versions(ROOT, "settings.json")[0]),
            ):
                assert not staged.is_symlink()
                assert os.path.samefile(staged, kept)
    # Removing the staged name leaves the kept file.
    assert held.growing(ROOT, "log.jsonl").read_bytes() == TURN_1
    assert held.versions(ROOT, "settings.json")[0].read_bytes() == SETTINGS_1
    assert os.stat(held.growing(ROOT, "log.jsonl")).st_nlink == 1


@pytest.mark.parametrize("mask", [0o000, 0o777])
def test_every_directory_staged_is_private_whatever_the_umask(held, harness, umask, mask):
    with held.writing() as writer:
        writer.add_growing(ROOT, "runs/1/log.jsonl", harness("log.jsonl", TURN_1))
        umask(mask)
        with writer.scratch() as scratch:
            stage(held, ROOT, scratch / "work" / "staged")
            staged = scratch / "work" / "staged"
            assert {_mode(path) for path in (staged.parent, staged, staged / "runs", staged / "runs" / "1")} == {0o700}
            assert _mode(staged / "runs" / "1" / "log.jsonl") == 0o600


def test_a_session_the_cassette_holds_nothing_of_stages_an_empty_directory(held):
    with held.writing() as writer:
        with writer.scratch() as scratch:
            assert stage(held, FORK, scratch / "staged") == {}
            assert (scratch / "staged").is_dir() and _tree(scratch / "staged") == {}


@pytest.mark.parametrize("there", ["directory", "file", "link"])
def test_a_directory_that_is_there_already_is_refused_and_left_as_it_is(held, harness, there):
    with held.writing() as writer:
        writer.add_growing(ROOT, "log.jsonl", harness("log.jsonl", TURN_1))
        with writer.scratch() as scratch:
            target = scratch / "staged"
            if there == "directory":
                target.mkdir()
            elif there == "file":
                target.write_bytes(b"")
            else:
                target.symlink_to(scratch / "nowhere")
            with pytest.raises(StageError, match="is there already"):
                stage(held, ROOT, target)
            assert sorted(path.name for path in scratch.iterdir()) == ["staged"]
            if there == "directory":
                assert list(target.iterdir()) == []
            elif there == "file":
                assert target.read_bytes() == b""
            else:
                assert target.is_symlink()


@pytest.mark.parametrize(
    "growing, rewritten",
    [("state", "state"), ("state", "state/mode.json"), ("state/log.jsonl", "state")],
    ids=["one-name", "a-file-where-a-directory-is-needed", "a-directory-where-a-file-is-needed"],
)
def test_two_files_whose_names_cannot_both_be_in_one_directory_are_refused(held, harness, growing, rewritten):
    with held.writing() as writer:
        writer.add_growing(ROOT, growing, harness("log.jsonl", TURN_1))
        writer.add_rewritten(ROOT, rewritten, harness("settings.json", SETTINGS_1))
        with writer.scratch() as scratch:
            with pytest.raises(StageError, match="cannot both be in one directory"):
                stage(held, ROOT, scratch / "staged")


def test_a_session_id_that_is_not_plain_is_refused(held):
    with held.writing() as writer:
        with writer.scratch() as scratch:
            with pytest.raises(CassetteError):
                stage(held, "../" + ROOT, scratch / "staged")
