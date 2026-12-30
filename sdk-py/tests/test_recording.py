"""A recording keeps the calls of every process that made one.

Every Python process the agent starts loads the shim. Each keeps its calls in a file of its
own, and the first process of the recording writes the fixture from the calls of all of them.

The real-process tests put a `sitecustomize.py` on PYTHONPATH, as the CLI does, so that a
child process loads the shim without importing it. No test can reach a provider: every client
has a transport that answers the call itself.
"""

import json
import os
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

    def run(script: str, slug: str | None = SLUG):
        done = _run(
            POST + "import os, subprocess, sys\n" + script,
            PYTHONPATH=f"{site}{os.pathsep}{sdk}",
            HALLEY_RECORD="1",
            HALLEY_FIXTURES_DIR=str(fixtures),
            TMPDIR=str(temp),
            **({"HALLEY_FIXTURE_SLUG": slug} if slug else {}),
        )
        assert done.returncode == 0, done.stdout + done.stderr
        # The recording's own directory is under TMPDIR, and is gone once the fixture is written.
        assert list(temp.iterdir()) == []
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
def test_a_forked_child_that_runs_its_exit_handlers_writes_no_fixture_of_its_own(record):
    recorded, done = record(
        "post('before the fork')\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        "    post('in the forked child')\n"
        "    sys.exit(0)\n"
        "os.waitpid(pid, 0)\n"
        "post('after the child')\n"
    )

    assert recorded == ["before the fork", "in the forked child", "after the child"]
    assert done.stdout.count("wrote ") == 1


def test_a_process_that_replaces_itself_still_writes_the_fixture(record):
    """`exec` keeps the pid and the environment: the new program is the first process still."""
    agent = POST + "post('after exec')"
    recorded, _ = record(f"sys.stdout.flush()\nos.execv(sys.executable, [sys.executable, '-c', {agent!r}])\n")

    assert recorded == ["after exec"]


def test_a_call_made_after_the_first_process_has_exited_is_reported_not_recorded(record):
    """The child's stdin closes when the parent exits, which is after the parent's exit handlers."""
    late = POST + "import sys\nsys.stdin.read()\npost('too late')\nprint('child finished')"
    recorded, done = record(
        "post('from the parent')\n"
        f"subprocess.Popen([sys.executable, '-c', {late!r}], stdin=subprocess.PIPE)\n"
    )

    assert recorded == ["from the parent"]
    assert "call #0 is not in the recording" in done.stdout
    assert "child finished" in done.stdout


# ── The shim, in this process ────────────────────────────────────────────


@pytest.fixture
def recording(tmp_path, monkeypatch):
    """Start recording in this process as the first, or as a process started by `first`."""
    calls = str(tmp_path / "given" / "calls")
    _run_files.start_recording(calls)
    monkeypatch.setenv("HALLEY_FIXTURES_DIR", str(tmp_path / "fixtures"))
    monkeypatch.setenv("HALLEY_FIXTURE_SLUG", SLUG)
    monkeypatch.setenv(recorder.CALLS_VAR, calls)

    def start(first: int | None = None) -> str:
        monkeypatch.setenv(recorder.FIRST_VAR, str(first or os.getpid()))
        with patch("atexit.register"):
            recorder.patch()
        return calls

    yield start
    recorder.unpatch()
    recorder._observations.clear()


def test_a_call_is_on_disk_as_soon_as_it_is_recorded(recording):
    httpx = pytest.importorskip("httpx")
    calls = recording()

    _call(httpx, "Client", _answers(httpx, json=RECORDED))

    assert _run_files.load_recorded(calls) == recorder._observations
    assert [call["output_body"] for call in _run_files.load_recorded(calls)] == [RECORDED]


def test_a_process_that_is_not_the_first_writes_no_fixture(recording, tmp_path):
    httpx = pytest.importorskip("httpx")
    calls = recording(first=os.getpid() + 1)

    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    recorder._on_exit()

    assert not (tmp_path / "fixtures").exists()
    assert len(_run_files.load_recorded(calls)) == 1


def test_the_first_process_writes_the_fixture_and_removes_the_calls(recording, tmp_path):
    httpx = pytest.importorskip("httpx")
    calls = recording()

    _call(httpx, "Client", _answers(httpx, json=RECORDED))
    recorder._on_exit()

    fixture = json.loads((tmp_path / "fixtures" / f"{SLUG}.json").read_text())
    assert fixture["source_run_id"] == recorder._run_id
    assert len(fixture["observations"]) == 1
    assert not Path(f"{calls}.d").exists()
    # The directory around the calls was given to the shim, not made by it, and stays.
    assert Path(calls).parent.is_dir()


def test_nothing_recorded_reads_as_an_empty_list(tmp_path):
    assert _run_files.load_recorded(str(tmp_path / "nothing")) == []


def test_a_first_process_whose_directory_is_gone_makes_a_new_one(tmp_path, monkeypatch):
    """A pid can come round again: the directory an earlier process of that pid named is not this one's."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.setenv(recorder.CALLS_VAR, str(tmp_path / "gone" / "calls"))
    monkeypatch.setenv(recorder.FIRST_VAR, str(os.getpid()))

    calls, first = recorder._join_recording()

    assert first == str(os.getpid())
    assert Path(f"{calls}.d").is_dir() and Path(calls).parent.parent == tmp_path
    assert os.environ[recorder.CALLS_VAR] == calls
