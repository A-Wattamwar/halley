"""A miss ends the run, whichever thread made the call.

`SystemExit` raised in a thread the agent started ends that thread alone, so the shim ends the
process itself from there. That cannot be tried inside the test process: each test runs a
script as the agent, in a process of its own.

No test can reach a provider. Every client has a transport that answers 500, so a request the
shim lets through fails the script.
"""

import os

import pytest

from halley_sdk import _run_files

from .test_http_libraries import REQUEST, URL, _fixture, _run

CLIENT = "httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500)))"
# A request the one-call fixture does not hold, and the one it does.
MISS = f"{CLIENT}.post({URL!r}, json={{'other': 1}}).raise_for_status()"
HIT = f"{CLIENT}.post({URL!r}, json={REQUEST!r}).raise_for_status()"
# The same miss, made in a thread the agent starts and waits for.
MISS_IN_A_THREAD = (
    "import halley_sdk.auto, httpx, threading\n"
    f"thread = threading.Thread(target=lambda: {MISS})\n"
    "thread.start()\n"
    "thread.join()\n"
)


def test_a_miss_in_a_thread_ends_the_run_with_78(tmp_path):
    done = _run(MISS_IN_A_THREAD + "print('main thread continues')\n", HALLEY_REPLAY=_fixture(tmp_path))

    assert done.returncode == 78
    assert "REPLAY MISS at call #0" in done.stdout
    assert "1 pure-misses" in done.stdout
    assert "main thread continues" not in done.stdout


def test_a_miss_in_a_thread_does_not_leave_the_main_thread_waiting(tmp_path):
    """The thread that made the call is gone, and so is the answer the main thread waits for."""
    done = _run(
        "import halley_sdk.auto, httpx, threading\n"
        "answered = threading.Event()\n"
        "def work():\n"
        f"    {MISS}\n"
        "    answered.set()\n"
        "threading.Thread(target=work, daemon=True).start()\n"
        "answered.wait(20)\n"
        "print('waited out')\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "waited out" not in done.stdout


def test_output_written_before_a_miss_in_a_thread_is_not_lost(tmp_path):
    """Both streams are pipes here. Text stays in a buffer until a flush: on stdout until the
    shim prints the miss, on stderr until the line ends."""
    done = _run(
        "import sys\nprint('before the miss')\nsys.stderr.write('half a line on stderr')\n" + MISS_IN_A_THREAD,
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "before the miss" in done.stdout
    assert "half a line on stderr" in done.stderr


def test_a_closed_stream_does_not_keep_the_run_alive(tmp_path):
    done = _run("import sys\nsys.stderr.close()\n" + MISS_IN_A_THREAD + "print('main thread continues')\n", HALLEY_REPLAY=_fixture(tmp_path))

    assert done.returncode == 78
    assert "main thread continues" not in done.stdout


def test_calls_served_before_a_miss_in_a_thread_are_kept(tmp_path):
    served = str(tmp_path / "served.json")
    done = _run(
        f"import halley_sdk.auto, httpx\n{HIT}\n" + MISS_IN_A_THREAD,
        HALLEY_REPLAY=_fixture(tmp_path),
        HALLEY_SERVED_JSON=served,
    )

    assert done.returncode == 78
    assert [entry["source"] for entry in _run_files.load_served(served)] == ["cassette"]


def test_the_irreversible_tool_guard_in_a_thread_ends_the_run_with_79(tmp_path):
    call = {"model": "gpt-4o-mini", "tools": [{"type": "function", "function": {"name": "send_email"}}]}
    done = _run(
        "import halley_sdk.auto, httpx, threading\n"
        f"thread = threading.Thread(target=lambda: {CLIENT}.post({URL!r}, json={call!r}))\n"
        "thread.start()\n"
        "thread.join()\n"
        "print('main thread continues')\n",
        HALLEY_REPLAY=_fixture(tmp_path),
        HALLEY_HYBRID="1",
        HALLEY_IRREVERSIBLE_TOOLS="send_email",
    )

    assert done.returncode == 79
    assert "IRREVERSIBLE TOOL GUARD" in done.stdout
    assert "main thread continues" not in done.stdout


def test_a_miss_in_a_pool_thread_ends_the_run_with_78(tmp_path):
    done = _run(
        "import halley_sdk.auto, httpx\n"
        "from concurrent.futures import ThreadPoolExecutor\n"
        "with ThreadPoolExecutor() as pool:\n"
        f"    pool.submit(lambda: {MISS}).result()\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78


def test_a_miss_in_the_main_thread_still_unwinds_the_agent(tmp_path):
    """In the main thread a miss is `SystemExit`, so `finally` blocks and exit handlers run."""
    done = _run(
        "import atexit, halley_sdk.auto, httpx\n"
        "atexit.register(print, 'exit handler ran')\n"
        "try:\n"
        f"    {MISS}\n"
        "finally:\n"
        "    print('finally ran')\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "finally ran" in done.stdout
    assert "exit handler ran" in done.stdout


# ── A child the agent forks ───────────────────────────────────────────────
#
# A child made by `os.fork()` has one thread, the one that forked, and Python makes it the
# child's main thread. Each script prints how its child exited. The child's client does not
# read the system's proxy settings: on macOS that lookup aborts a child forked from a thread.

needs_fork = pytest.mark.skipif(not hasattr(os, "fork"), reason="os.fork is not available")
CHILD_CLIENT = "httpx.Client(trust_env=False, transport=httpx.MockTransport(lambda request: httpx.Response(500)))"


def _fork_and_call(call: str, in_a_thread: bool) -> str:
    """A script that forks, from a thread or from the main thread, and makes `call` in the child."""
    script = (
        "import atexit, halley_sdk.auto, httpx, os, threading, warnings\n"
        "warnings.simplefilter('ignore', DeprecationWarning)  # fork() with threads running\n"
        "def fork_and_call():\n"
        "    pid = os.fork()\n"
        "    if pid == 0:\n"
        "        atexit.register(print, 'exit handler ran', flush=True)\n"
        "        try:\n"
        f"            {call}\n"
        "        finally:\n"
        "            print('finally ran', flush=True)\n"
        "        os._exit(3)  # the call did not end the child\n"
        "    _, status = os.waitpid(pid, 0)\n"
        "    print('child exited with', os.waitstatus_to_exitcode(status), flush=True)\n"
    )
    if in_a_thread:
        return script + "thread = threading.Thread(target=fork_and_call)\nthread.start()\nthread.join()\n"
    return script + "fork_and_call()\n"


CHILD_MISS = f"{CHILD_CLIENT}.post({URL!r}, json={{'other': 1}}).raise_for_status()"


@needs_fork
def test_a_miss_in_a_child_forked_from_a_thread_ends_the_child_with_78(tmp_path):
    """The child unwinds to the end of the thread's function, then ends: its exit handlers do
    not run, as they do not when such a child returns from that function."""
    done = _run(_fork_and_call(CHILD_MISS, in_a_thread=True), HALLEY_REPLAY=_fixture(tmp_path))

    assert "REPLAY MISS at call #0" in done.stdout
    assert "child exited with 78" in done.stdout
    assert "finally ran" in done.stdout
    assert "exit handler ran" not in done.stdout


@needs_fork
def test_a_child_forked_from_a_thread_that_loads_the_shim_itself_ends_with_78(tmp_path):
    script = _fork_and_call(CHILD_MISS, in_a_thread=True).replace(
        "import atexit, halley_sdk.auto, httpx,", "import atexit, httpx,"
    ).replace("    if pid == 0:\n", "    if pid == 0:\n        import halley_sdk.auto\n")
    done = _run(script, HALLEY_REPLAY=_fixture(tmp_path))

    assert "REPLAY mode=pure active" in done.stdout
    assert "child exited with 78" in done.stdout


@needs_fork
def test_a_miss_in_a_pool_worker_forked_from_a_thread_fails_the_run(tmp_path):
    """`ProcessPoolExecutor` passes the worker's `SystemExit` to the process that reads the
    result, so it reaches the agent's main thread, past an `except Exception`."""
    done = _run(
        "import halley_sdk.auto, httpx, threading, warnings\n"
        "import multiprocessing\n"
        "from concurrent.futures import ProcessPoolExecutor\n"
        "warnings.simplefilter('ignore', DeprecationWarning)\n"
        "def miss():\n"
        f"    {CHILD_MISS}\n"
        "pool = ProcessPoolExecutor(1, mp_context=multiprocessing.get_context('fork'))\n"
        "futures = []\n"
        "# The worker is forked from this thread, on the first submit.\n"
        "thread = threading.Thread(target=lambda: futures.append(pool.submit(miss)))\n"
        "thread.start()\n"
        "thread.join()\n"
        "try:\n"
        "    futures[0].result()\n"
        "except Exception as error:\n"
        "    print('agent caught', type(error).__name__, flush=True)\n"
        "print('agent went on', flush=True)\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78, done.stdout + done.stderr
    assert "agent went on" not in done.stdout


@needs_fork
def test_a_miss_in_a_child_forked_from_a_thread_threading_did_not_start_ends_the_child_with_78(tmp_path):
    done = _run(
        "import _thread, halley_sdk.auto, httpx, os, threading, warnings\n"
        "warnings.simplefilter('ignore', DeprecationWarning)\n"
        "done = threading.Event()\n"
        "def fork_and_call():\n"
        "    pid = os.fork()\n"
        "    if pid == 0:\n"
        f"        {CHILD_MISS}\n"
        "        os._exit(3)\n"
        "    _, status = os.waitpid(pid, 0)\n"
        "    print('child exited with', os.waitstatus_to_exitcode(status), flush=True)\n"
        "    done.set()\n"
        "_thread.start_new_thread(fork_and_call, ())\n"
        "done.wait(20)\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert "child exited with 78" in done.stdout


@needs_fork
def test_a_miss_in_a_grandchild_forked_from_the_main_thread_of_a_child_forked_from_a_thread(tmp_path):
    """The grandchild's main thread is the thread its parent was forked from, so it too is
    still in that thread's function."""
    grandchild = (
        "pid = os.fork()\n"
        "            if pid == 0:\n"
        "                try:\n"
        f"                    {CHILD_MISS}\n"
        "                finally:\n"
        "                    print('grandchild finally ran', flush=True)\n"
        "                os._exit(3)\n"
        "            _, status = os.waitpid(pid, 0)\n"
        "            print('grandchild exited with', os.waitstatus_to_exitcode(status), flush=True)"
    )
    done = _run(_fork_and_call(grandchild, in_a_thread=True), HALLEY_REPLAY=_fixture(tmp_path))

    assert "grandchild exited with 78" in done.stdout
    assert "grandchild finally ran" in done.stdout
    assert "child exited with 3" in done.stdout


@needs_fork
def test_an_error_of_the_agents_own_in_a_child_forked_from_a_thread_is_still_reported(tmp_path):
    """The hook that ends such a child on a miss hands anything else to the hook before it."""
    call = (
        "try:\n"
        f"                {CHILD_MISS}\n"
        "            except SystemExit:\n"
        "                print('agent caught the miss', flush=True)\n"
        "            raise ValueError('an error of the agent')"
    )
    done = _run(_fork_and_call(call, in_a_thread=True), HALLEY_REPLAY=_fixture(tmp_path))

    assert "agent caught the miss" in done.stdout
    assert "ValueError: an error of the agent" in done.stderr
    assert "child exited with 0" in done.stdout


@needs_fork
def test_the_irreversible_tool_guard_in_a_child_forked_from_a_thread_ends_the_child_with_79(tmp_path):
    body = {"model": "gpt-4o-mini", "tools": [{"type": "function", "function": {"name": "send_email"}}]}
    done = _run(
        _fork_and_call(f"{CHILD_CLIENT}.post({URL!r}, json={body!r})", in_a_thread=True),
        HALLEY_REPLAY=_fixture(tmp_path),
        HALLEY_HYBRID="1",
        HALLEY_IRREVERSIBLE_TOOLS="send_email",
    )

    assert "IRREVERSIBLE TOOL GUARD" in done.stdout
    assert "child exited with 79" in done.stdout


@needs_fork
def test_a_miss_in_a_child_forked_from_the_main_thread_still_unwinds_the_child(tmp_path):
    call = f"{CHILD_CLIENT}.post({URL!r}, json={{'other': 1}}).raise_for_status()"
    done = _run(_fork_and_call(call, in_a_thread=False), HALLEY_REPLAY=_fixture(tmp_path))

    assert "child exited with 78" in done.stdout
    assert "finally ran" in done.stdout
    assert "exit handler ran" in done.stdout


# ── A report that cannot be made ──────────────────────────────────────────
#
# An exception in a thread ends that thread alone, as `SystemExit` does. So the run has to end
# from a thread even when the shim cannot say why. The shim prints when it loads, so each
# script loads it before it takes the standard output away.

# What the main thread writes if it is still there after the thread has ended.
WENT_ON = "import os\nos.write(2, b'main thread continues')\n"


def test_a_closed_standard_output_does_not_keep_the_run_alive(tmp_path):
    done = _run(
        "import halley_sdk.auto, sys\nsys.stdout.close()\n" + MISS_IN_A_THREAD + WENT_ON,
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "main thread continues" not in done.stderr
    assert "I/O operation on closed file" in done.stderr


def test_a_standard_output_that_nobody_reads_does_not_keep_the_run_alive(tmp_path):
    done = _run(
        "import halley_sdk.auto, os\n"
        "read_end, write_end = os.pipe()\n"
        "os.close(read_end)\n"
        "os.dup2(write_end, 1)\n" + MISS_IN_A_THREAD + WENT_ON,
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "main thread continues" not in done.stderr
    assert "BrokenPipeError" in done.stderr


def test_a_report_that_fails_does_not_keep_the_run_alive(tmp_path):
    """As when the hybrid cassette cannot be written."""
    done = _run(
        "import halley_sdk.auto\n"
        "from halley_sdk import replayer\n"
        "def fails():\n"
        "    raise OSError('the report fails')\n"
        "replayer._finish = fails\n" + MISS_IN_A_THREAD + WENT_ON,
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "REPLAY MISS at call #0" in done.stdout
    assert "the report fails" in done.stderr
    assert "main thread continues" not in done.stderr


def test_nothing_to_report_on_does_not_keep_the_run_alive(tmp_path):
    """The reason cannot be printed, and the standard error is closed too."""
    done = _run(
        "import halley_sdk.auto, sys\nsys.stdout.close()\nsys.stderr.close()\n" + MISS_IN_A_THREAD + WENT_ON,
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "main thread continues" not in done.stderr
