"""A session cassette's directory: where it is, who can read it, and how it is added to.

Every file a test adds is written by the test. No recorded session is read.
"""

import os
import stat

import pytest

from halley_sdk.session import cassette
from halley_sdk.session.cassette import Cassette, CassetteError

ROOT = "0b7f6a52-1c3e-4d8a-9f60-2e5d7c8b9a10"


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """A home of the test's own, so nothing is read from or written to the real one."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.delenv("HALLEY_SESSIONS_DIR", raising=False)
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
