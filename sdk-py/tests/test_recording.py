"""A recording keeps the calls of every process that made one.

Every Python process the agent starts loads the shim. Each keeps its calls in a file of its
own, and writes the fixture from the calls of all of them when it exits.

The real-process tests put a `sitecustomize.py` on PYTHONPATH, as the CLI does, so that a
child process loads the shim without importing it. No test can reach a provider: every client
has a transport that answers the call itself.
"""

import errno
import json
import os
import shlex
import shutil
import sys
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from halley_sdk import _run_files, recorder

from .test_http_libraries import RECORDED, _answers, _call, _run

SLUG = "two-processes"
# `post(text)` makes one call whose prompt is `text`, answered by the transport.
POST = (
    "import httpx\n"
    "def post(text):\n"
    "    answer = {'choices': [{'message': {'role': 'assistant', 'content': 'ok'}}]}\n"
    "    client = httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(200, json=answer)))\n"
    "    client.post('https://api.openai.com/v1/chat/completions',\n"
    "                json={'model': 'gpt-4o-mini', 'messages': [{'role': 'user', 'content': text}]})\n"
)


def child(*lines: str) -> str:
    """A statement that runs `lines` in a Python child and waits for it."""
    return f"subprocess.run([sys.executable, '-c', {POST + chr(10).join(lines)!r}], check=True)"


@pytest.fixture
def record(tmp_path):
    """Run a script as the agent of a recording, the way the CLI starts one.

    Returns when the agent and every process it started have exited: they share the pipes
    `_run` reads to the end. Gives back the prompts in the fixture, in order, and the run.
    """
    site, fixtures, temp = tmp_path / "site", tmp_path / "fixtures", tmp_path / "temp"
    site.mkdir()
    temp.mkdir()
    (site / "sitecustomize.py").write_text("import halley_sdk.auto\n")
    sdk = Path(__file__).resolve().parents[1]

    def run(script: str, slug: str | None = SLUG, leaves_calls: bool = False):
        done = _run(
            POST + "import os, subprocess, sys\n" + script,
            PYTHONPATH=f"{site}{os.pathsep}{sdk}",
            HALLEY_RECORD="1",
            HALLEY_FIXTURES_DIR=str(fixtures),
            TMPDIR=str(temp),
            **({"HALLEY_FIXTURE_SLUG": slug} if slug else {}),
        )
        assert done.returncode == 0, done.stdout + done.stderr
        # The recording's own directory is under TMPDIR, and is gone once the fixture is written,
        # unless the last process to leave it did not run its exit handlers.
        assert (list(temp.iterdir()) != []) == leaves_calls
        return prompts(fixtures), done

    return run


def prompts(fixtures: Path, slug: str = SLUG) -> list[str]:
    """The prompt of each call in a fixture, in the fixture's order."""
    if not (fixtures / f"{slug}.json").exists():
        return []
    observations = json.loads((fixtures / f"{slug}.json").read_text())["observations"]
    assert [o["index"] for o in observations] == list(range(len(observations)))
    assert [o["span_id"] for o in observations] == [f"{i:016X}" for i in range(len(observations))]
    bodies = [fixtures / o["input_body_ref"].removeprefix("halley/fixtures/") for o in observations]
    return [json.loads(body.read_text())["messages"][0]["content"] for body in bodies]


# ── Real processes ───────────────────────────────────────────────────────


def test_a_parent_and_a_child_that_each_make_a_call_are_both_recorded(record):
    recorded, _ = record("post('from the parent')\n" + child("post('from the child')"))

    assert recorded == ["from the parent", "from the child"]


def test_calls_are_in_the_order_they_started_whichever_process_made_them(record):
    recorded, _ = record(
        "post('parent, first')\n" + child("post('child')") + "\npost('parent, last')\n"
    )

    assert recorded == ["parent, first", "child", "parent, last"]


def test_a_launcher_that_makes_no_call_writes_its_childs_calls(record, tmp_path):
    recorded, done = record(
        "from halley_sdk import recorder\nprint('launcher run id', recorder._run_id)\n" + child("post('from the agent')")
    )

    assert recorded == ["from the agent"]
    # One run, whichever process made the call: the fixture carries the first process's run id.
    fixture = json.loads((tmp_path / "fixtures" / f"{SLUG}.json").read_text())
    assert f"launcher run id {fixture['source_run_id']}" in done.stdout


def test_a_recording_with_no_call_writes_no_fixture(record, tmp_path):
    _, done = record(child("pass"))

    assert not (tmp_path / "fixtures").exists()
    assert "no observations captured" in done.stdout


def test_a_child_of_a_child_is_recorded_too(record):
    grandchild = "subprocess.run([sys.executable, '-c', POST + 'post(\"from the grandchild\")'], check=True)"
    recorded, _ = record(
        "post('from the parent')\n"
        + child("import subprocess, sys", f"POST = {POST!r}", "post('from the child')", grandchild)
    )

    assert recorded == ["from the parent", "from the child", "from the grandchild"]


def test_one_fixture_is_written_when_no_slug_is_given(record, tmp_path):
    record("post('from the parent')\n" + child("post('from the child')"), slug=None)

    [fixture] = (tmp_path / "fixtures").glob("*.json")
    assert prompts(tmp_path / "fixtures", fixture.stem) == ["from the parent", "from the child"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_that_leaves_without_exit_handlers_is_recorded(record):
    recorded, _ = record(
        "post('before the fork')\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    post('in the forked child')\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n"
    )

    assert recorded == ["before the fork", "in the forked child"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_that_runs_its_exit_handlers_writes_no_fixture_of_its_own(record, tmp_path):
    recorded, _ = record(
        "post('before the fork')\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    post('in the forked child')\n"
        "    sys.exit(0)\n"
        "os.waitpid(pid, 0)\n"
        "post('after the child')\n"
    )

    assert recorded == ["before the fork", "in the forked child", "after the child"]
    assert [f.name for f in (tmp_path / "fixtures").glob("*.json")] == [f"{SLUG}.json"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_that_outlives_its_parent_is_recorded(record):
    recorded, _ = record(
        "post('before the fork')\n"
        "if os.fork() == 0:\n"
        "    import time\n"
        "    time.sleep(1)\n"
        "    post('in the child, after the parent has exited')\n"
        "    sys.exit(0)\n"
    )

    assert recorded == ["before the fork", "in the child, after the parent has exited"]


def test_a_process_that_replaces_itself_still_writes_the_fixture(record):
    """`exec` keeps the environment: the new program takes up the recording."""
    agent = POST + "post('after exec')"
    recorded, _ = record(f"sys.stdout.flush()\nos.execv(sys.executable, [sys.executable, '-c', {agent!r}])\n")

    assert recorded == ["after exec"]


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs /bin/sh")
def test_a_first_process_that_replaces_itself_with_a_shell_has_its_childs_calls_written(record):
    """As `python -m dotenv run -- sh -c 'python agent.py'` does. `; true` keeps the shell from
    replacing itself with the agent, as some shells do with a last command."""
    agent = f"{shlex.quote(sys.executable)} -c {shlex.quote(POST + 'post(chr(97))')}; true"
    recorded, _ = record(f"sys.stdout.flush()\nos.execv('/bin/sh', ['sh', '-c', {agent!r}])\n")

    assert recorded == ["a"]


def test_a_first_process_that_leaves_without_exit_handlers_has_its_childs_calls_written(record):
    """Its directory of calls stays: no process of the recording is left to remove it."""
    recorded, _ = record(
        child("post('from the agent')") + "\nsys.stdout.flush()\nos._exit(0)\n", leaves_calls=True
    )

    assert recorded == ["from the agent"]


def test_a_call_a_child_makes_after_its_parent_has_exited_is_recorded(record, tmp_path):
    """The child's stdin closes when the parent exits, which is after the parent's exit handlers.
    The parent waits until the child has loaded the shim."""
    ready = str(tmp_path / "ready")
    late = POST + f"import sys\nopen({ready!r}, 'w').close()\nsys.stdin.read()\npost('later')\nprint('child finished')"
    recorded, done = record(
        "import time\n"
        "post('from the parent')\n"
        f"subprocess.Popen([sys.executable, '-c', {late!r}], stdin=subprocess.PIPE)\n"
        f"while not os.path.exists({ready!r}):\n"
        "    time.sleep(0.01)\n"
    )

    assert recorded == ["from the parent", "later"]
    assert "child finished" in done.stdout


def test_a_child_asked_for_a_fixture_of_its_own_writes_it(record, tmp_path):
    inner = tmp_path / "inner"
    inner_agent = POST + "post('inner')"
    recorded, _ = record(
        "post('outer')\n"
        f"env = dict(os.environ, HALLEY_FIXTURES_DIR={str(inner)!r}, HALLEY_FIXTURE_SLUG='inner')\n"
        f"subprocess.run([sys.executable, '-c', {inner_agent!r}], env=env, check=True)\n"
        "post('outer again')\n"
    )

    assert recorded == ["outer", "outer again"]
    assert prompts(inner, "inner") == ["inner"]


@pytest.mark.skipif(not os.path.exists("/bin/sh"), reason="needs /bin/sh")
def test_a_child_started_after_the_recording_has_ended_records_nothing(record):
    """A fixture written again from that child's calls alone would lose the others. The child
    is started through a shell, so that its Python loads the shim after the parent has exited."""
    late = POST + "post('too late')\nprint('child finished')"
    shell = 'sleep 1; exec "$0" -c "$1"'
    recorded, done = record(
        "post('from the parent')\n"
        f"subprocess.Popen(['/bin/sh', '-c', {shell!r}, sys.executable, {late!r}])\n"
    )

    assert recorded == ["from the parent"]
    assert "call #0 is not recorded: every other process of its recording has exited" in done.stdout
    assert "child finished" in done.stdout


# ── The shim, in this process ────────────────────────────────────────────


@pytest.fixture
def recording(tmp_path, monkeypatch):
    """Start recording in this process, as the first of a recording."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.setenv("HALLEY_FIXTURES_DIR", str(tmp_path / "fixtures"))
    monkeypatch.setenv("HALLEY_FIXTURE_SLUG", SLUG)
    monkeypatch.delenv(recorder.CALLS_VAR, raising=False)

    def start() -> str:
        with patch("atexit.register"):
            recorder.patch()
        return recorder._calls

    yield start
    recorder.unpatch()
    recorder._observations.clear()
    _run_files._forget_memberships()


def another_member(calls: str) -> int:
    """Another running process of the recording: hold a member's lock, as it would."""
    import fcntl

    held = os.open(f"{calls}.d/{os.getpid() + 1}.member", os.O_WRONLY | os.O_CREAT, 0o600)
    fcntl.flock(held, fcntl.LOCK_EX)
    return held


needs_fcntl = pytest.mark.skipif(_run_files.fcntl is None, reason="needs fcntl")


def test_a_call_is_on_disk_as_soon_as_it_is_recorded(recording):
    httpx = pytest.importorskip("httpx")
    calls = recording()

    _call(httpx, "Client", _answers(httpx, json=RECORDED))

    assert _run_files.load_recorded(calls) == recorder._observations
    assert [call["output_body"] for call in _run_files.load_recorded(calls)] == [RECORDED]


@needs_fcntl
def test_a_process_that_leaves_before_another_writes_the_fixture_and_keeps_the_calls(recording, tmp_path):
    httpx = pytest.importorskip("httpx")
    calls = recording()
    held = another_member(calls)

    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    recorder._on_exit()
    os.close(held)

    assert len(json.loads((tmp_path / "fixtures" / f"{SLUG}.json").read_text())["observations"]) == 1
    assert len(_run_files.load_recorded(calls)) == 1


@needs_fcntl
def test_a_process_with_no_call_that_leaves_before_another_writes_nothing(recording, tmp_path):
    calls = recording()
    held = another_member(calls)

    recorder._on_exit()
    os.close(held)

    assert not (tmp_path / "fixtures").exists()
    assert Path(f"{calls}.d").is_dir()


@needs_fcntl
def test_the_last_process_to_leave_writes_the_fixture_and_removes_the_calls(recording, tmp_path):
    httpx = pytest.importorskip("httpx")
    calls = recording()
    # A member whose process is gone, as one that was killed leaves it: its lock is not held.
    Path(f"{calls}.d/{os.getpid() + 1}.member").touch()

    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    recorder._on_exit()

    fixture = json.loads((tmp_path / "fixtures" / f"{SLUG}.json").read_text())
    assert fixture["source_run_id"] == recorder._run_id
    assert len(fixture["observations"]) == 1
    assert list(tmp_path.glob("halley-record-*")) == []


def test_a_call_that_cannot_be_kept_does_not_fail_the_agents_call(recording, capsys):
    httpx = pytest.importorskip("httpx")
    recording()

    def full(path, call):
        raise OSError(errno.ENOSPC, "No space left on device")

    with patch.object(_run_files, "append_recorded", full):
        response = _call(httpx, "Client", _answers(httpx, json=RECORDED))

    assert response.json() == RECORDED
    assert "call #0 is not in the recording" in capsys.readouterr().err


def test_a_fixture_that_cannot_be_written_leaves_the_calls(recording, monkeypatch, capsys):
    httpx = pytest.importorskip("httpx")
    calls = recording()
    _call(httpx, "Client", _answers(httpx, json=RECORDED))

    def fails(**kwargs):
        raise OSError("the fixture cannot be written")

    monkeypatch.setattr(recorder, "write_fixture", fails)
    with pytest.raises(OSError, match="cannot be written"):
        recorder._on_exit()

    assert len(_run_files.load_recorded(calls)) == 1
    assert f"The calls are kept in {calls}.d" in capsys.readouterr().err


def test_a_call_made_once_the_recording_has_ended_does_not_make_its_directory_again(recording, capsys):
    httpx = pytest.importorskip("httpx")
    calls = recording()
    shutil.rmtree(f"{calls}.d")

    _call(httpx, "Client", _answers(httpx, json=RECORDED))

    assert not Path(f"{calls}.d").exists()
    assert "call #0 is not in the recording" in capsys.readouterr().out


def test_the_fixture_goes_where_it_was_asked_for_when_the_process_has_moved(recording, tmp_path, monkeypatch):
    httpx = pytest.importorskip("httpx")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HALLEY_FIXTURES_DIR", "relative")
    recording()
    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    (tmp_path / "elsewhere").mkdir()
    monkeypatch.chdir(tmp_path / "elsewhere")

    recorder._on_exit()

    assert (tmp_path / "relative" / f"{SLUG}.json").exists()


@needs_fcntl
def test_a_process_waits_for_another_that_is_writing_the_fixture(recording, tmp_path):
    import fcntl

    httpx = pytest.importorskip("httpx")
    calls = recording()
    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    writing = os.open(f"{calls}.d/.lock", os.O_WRONLY)
    fcntl.flock(writing, fcntl.LOCK_EX)

    leaving = threading.Thread(target=recorder._on_exit)
    leaving.start()
    leaving.join(0.5)
    waited = leaving.is_alive()
    os.close(writing)
    leaving.join(10)

    assert waited
    assert (tmp_path / "fixtures" / f"{SLUG}.json").exists()


def test_nothing_recorded_reads_as_an_empty_list(tmp_path):
    assert _run_files.load_recorded(str(tmp_path / "nothing")) == []
