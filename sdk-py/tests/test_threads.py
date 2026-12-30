"""A miss ends the run, whichever thread made the call.

`SystemExit` raised in a thread the agent started ends that thread alone, so the shim ends the
process itself from there. That cannot be tried inside the test process: each test runs a
script as the agent, in a process of its own.

No test can reach a provider. Every client has a transport that answers 500, so a request the
shim lets through fails the script.
"""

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
