"""A replay is evaluated on the calls of every process that served one.

Every Python process the agent starts loads the shim. Each keeps its served calls in a file of
its own, so one process cannot overwrite another's, and the evaluator reads them all.

The real-process tests put a `sitecustomize.py` on PYTHONPATH, as the CLI does, so that a
child process loads the shim without importing it. No test can reach a provider: a call the
cassette cannot answer ends the process, and pure mode refuses to resolve the provider's host.
"""

import json
import os
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from halley_sdk import _run_files, replayer
from halley_sdk.ci_runner import evaluate_fixture

from .test_http_libraries import RECORDED, REQUEST, URL, _answers, _call, _fixture, _run

# One call the one-call fixture answers. The transport fails it if the shim lets it through.
POST = f"httpx.Client(transport=httpx.MockTransport(lambda request: httpx.Response(500))).post({URL!r}, json={REQUEST!r}).raise_for_status()"
SERVE = f"import httpx; {POST}"
# A Python child that exits only after its parent has: its stdin closes when the parent exits.
OUTLIVING_CHILD = (
    "import subprocess, sys; "
    "subprocess.Popen([sys.executable, '-c', 'import sys; sys.stdin.read()'], stdin=subprocess.PIPE)"
)


@pytest.fixture
def run_agent(tmp_path):
    """Run a script as the agent of a replay, the way the CLI starts one.

    Returns when the agent and every process it started have exited: they share the pipes
    `_run` reads to the end. Gives back the served and cost paths the agent ran with.
    """
    site = tmp_path / "site"
    site.mkdir()
    (site / "sitecustomize.py").write_text("import halley_sdk.auto\n")
    sdk = Path(__file__).resolve().parents[1]
    served, cost = str(tmp_path / "served.json"), str(tmp_path / "cost.json")

    def run(script: str, observations: int = 1) -> tuple[str, str]:
        done = _run(
            script,
            PYTHONPATH=f"{site}{os.pathsep}{sdk}",
            HALLEY_REPLAY=_fixture(tmp_path, observations),
            HALLEY_SERVED_JSON=served,
            HALLEY_COST_JSON=cost,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return served, cost

    return run


def _sources(served_path: str) -> list[str]:
    return [entry["source"] for entry in _run_files.load_served(served_path)]


# ── Real processes ───────────────────────────────────────────────────────


def test_a_child_that_outlives_the_agent_keeps_the_agents_entries(run_agent):
    served, _ = run_agent(f"{SERVE}\n{OUTLIVING_CHILD}\n")

    assert _sources(served) == ["cassette"]


def test_a_launcher_that_outlives_the_agent_keeps_the_agents_entries(run_agent):
    served, _ = run_agent(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {SERVE!r}], check=True)\n")

    assert _sources(served) == ["cassette"]


def test_the_entries_of_an_agent_and_its_child_are_both_read(run_agent):
    served, _ = run_agent(
        f"{SERVE}\nimport subprocess, sys\nsubprocess.run([sys.executable, '-c', {SERVE!r}], check=True)\n"
    )

    assert _sources(served) == ["cassette", "cassette"]


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs os.fork")
def test_a_forked_child_writes_its_own_entries_once(run_agent):
    """A forked child inherits the parent's entries in memory and leaves without exit handlers."""
    served, _ = run_agent(
        f"{SERVE}\n"
        "import os\n"
        "pid = os.fork()\n"
        "if pid == 0:\n"
        f"    {POST}\n"
        "    os._exit(0)\n"
        "os.waitpid(pid, 0)\n",
        observations=2,
    )

    assert [entry["observation_index"] for entry in _run_files.load_served(served)] == [0, 1]


def test_the_evaluator_passes_a_replay_whose_launcher_served_nothing(run_agent, tmp_path):
    served, _ = run_agent(f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {SERVE!r}], check=True)\n")

    rows = evaluate_fixture(str(tmp_path / "one-call.json"), served)

    assert [(row["invariant_name"], row["passed"]) for row in rows] == [("no_invariants", True)]


def test_the_evaluator_writes_the_cost_of_every_process(run_agent, tmp_path):
    served, cost = run_agent(
        f"{SERVE}\nimport subprocess, sys\nsubprocess.run([sys.executable, '-c', {SERVE!r}], check=True)\n"
    )

    done = _run(
        "import runpy, sys\n"
        f"sys.argv = ['ci_runner', {str(tmp_path / 'one-call.json')!r}, {served!r}, {cost!r}]\n"
        "runpy.run_module('halley_sdk.ci_runner', run_name='__main__')\n"
    )

    assert done.returncode == 0, done.stderr
    assert json.loads(Path(cost).read_text()) == {"hits": 2, "live_calls": 0, "total_cost_usd": 0}


def _evaluate_as_the_cli_does(tmp_path, served: str, cost: str):
    return _run(
        "import runpy, sys\n"
        f"sys.argv = ['ci_runner', {str(tmp_path / 'one-call.json')!r}, {served!r}, {cost!r}]\n"
        "runpy.run_module('halley_sdk.ci_runner', run_name='__main__')\n"
    )


def test_a_cut_cassette_note_does_not_hide_the_results(run_agent, tmp_path):
    """A process killed while it wrote its note leaves half of one."""
    served, cost = run_agent(f"{SERVE}\n")
    notes = Path(f"{cost}.d")
    notes.mkdir()
    (notes / "1-cut.json").write_text('{"hybrid_cassette_sl')
    (notes / "2-whole.json").write_text('{"hybrid_cassette_slug": "one-call-hybrid-1"}')

    done = _evaluate_as_the_cli_does(tmp_path, served, cost)

    assert done.returncode == 0, done.stderr
    assert [(row["invariant_name"], row["passed"]) for row in json.loads(done.stdout)] == [("no_invariants", True)]
    assert json.loads(Path(cost).read_text()) == {
        "hits": 1, "live_calls": 0, "total_cost_usd": 0, "hybrid_cassette_slug": "one-call-hybrid-1",
    }


def test_a_cost_file_that_cannot_be_written_does_not_hide_the_results(run_agent, tmp_path):
    served, cost = run_agent(f"{SERVE}\n")
    Path(cost).mkdir()

    done = _evaluate_as_the_cli_does(tmp_path, served, cost)

    assert done.returncode == 0, done.stderr
    assert [(row["invariant_name"], row["passed"]) for row in json.loads(done.stdout)] == [("no_invariants", True)]
    assert "cost summary not written" in done.stderr


# ── The shim, in this process ────────────────────────────────────────────


@pytest.fixture
def replay(tmp_path, monkeypatch):
    """Start a replay of the one-call fixture that keeps its files; stop it afterwards."""
    served, cost = str(tmp_path / "served.json"), str(tmp_path / "cost.json")
    monkeypatch.setenv("HALLEY_SERVED_JSON", served)
    monkeypatch.setenv("HALLEY_COST_JSON", cost)

    def start(mode: str = "pure", observations: int = 1) -> tuple[str, str]:
        with patch("atexit.register"):
            replayer.patch(_fixture(tmp_path, observations), mode=mode)
        return served, cost

    yield start
    replayer.unpatch()


def test_a_call_is_on_disk_as_soon_as_it_is_served(replay):
    httpx = pytest.importorskip("httpx")
    served, _ = replay()
    assert _run_files.load_served(served) == []

    _call(httpx, "Client", _answers(httpx, json=RECORDED))

    assert _run_files.load_served(served) == replayer.get_served()
    assert _sources(served) == ["cassette"]


def test_a_hybrid_cassette_is_named_in_the_cost_summary(replay):
    httpx = pytest.importorskip("httpx")
    served, cost = replay("hybrid", observations=0)

    _call(httpx, "Client", _answers(httpx, json={**RECORDED, "usage": {"prompt_tokens": 1000, "completion_tokens": 1000}}))
    replayer._finish()

    summary = _run_files.cost_summary(_run_files.load_served(served), cost)
    assert (summary["hits"], summary["live_calls"]) == (0, 1)
    assert summary["total_cost_usd"] == replayer.get_live_calls()[0]["cost_usd"] > 0
    assert summary["hybrid_cassette_slug"].startswith("one-call-hybrid-")


# ── The files ────────────────────────────────────────────────────────────


@pytest.fixture
def as_process(monkeypatch):
    """Make the calls that follow come from another process, as `_run_files` tells them apart."""
    def switch(pid: int) -> None:
        monkeypatch.setattr(os, "getpid", lambda: pid)

    return switch


def test_no_file_at_all_means_no_shim_loaded(tmp_path):
    served = str(tmp_path / "served.json")
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"observations": [{"index": 0}], "invariants": {}}))

    assert _run_files.load_served(served) is None
    assert [(row["invariant_name"], row["passed"]) for row in evaluate_fixture(str(fixture), served)] == [
        ("replay", False)
    ]


def test_processes_are_interleaved_by_start_time_and_keep_their_own_order(tmp_path, as_process):
    served = str(tmp_path / "served.json")

    as_process(200)
    _run_files.append_served(served, {"call": "a1", "started_at_ms": 10})
    _run_files.append_served(served, {"call": "a2", "started_at_ms": 30})
    # A clock that stepped back must not reorder one process's calls.
    _run_files.append_served(served, {"call": "a3", "started_at_ms": 5})
    as_process(100)
    _run_files.append_served(served, {"call": "b1", "started_at_ms": 20})
    _run_files.append_served(served, {"call": "b2", "started_at_ms": 40})

    assert [entry["call"] for entry in _run_files.load_served(served)] == ["a1", "b1", "a2", "a3", "b2"]


def test_calls_that_tie_on_start_time_come_in_the_order_their_processes_began(tmp_path, as_process):
    """A parent whose pid sorts after its child's, as text, is still read first."""
    served = str(tmp_path / "served.json")

    as_process(9998)
    _run_files.append_served(served, {"call": "parent", "started_at_ms": 10})
    as_process(10003)
    _run_files.append_served(served, {"call": "child", "started_at_ms": 10})

    assert [entry["call"] for entry in _run_files.load_served(served)] == ["parent", "child"]


def test_threads_of_one_process_share_one_file(tmp_path):
    served = str(tmp_path / "served.json")
    together = threading.Barrier(8)

    def serve(thread: int) -> None:
        together.wait()
        _run_files.append_served(served, {"thread": thread})

    threads = [threading.Thread(target=serve, args=(thread,)) for thread in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(list(Path(f"{served}.d").iterdir())) == 1
    assert sorted(entry["thread"] for entry in _run_files.load_served(served)) == list(range(8))


def test_a_line_cut_short_by_a_killed_process_is_dropped(tmp_path):
    served = str(tmp_path / "served.json")
    _run_files.append_served(served, {"call": "whole"})
    [file] = Path(f"{served}.d").iterdir()
    with open(file, "a") as f:
        f.write('{"call": "cut sh')

    assert _run_files.load_served(served) == [{"call": "whole"}]


def test_the_cost_summary_counts_every_entry_and_names_every_cassette(tmp_path, as_process):
    cost = str(tmp_path / "cost.json")
    entries = [
        {"source": "cassette"},
        {"source": "live", "cost_usd": 0.25},
        {"source": "live", "cost_usd": 0.5},
    ]
    as_process(100)
    _run_files.note_cassette(cost, "slug-hybrid-1")
    as_process(200)
    _run_files.note_cassette(cost, "slug-hybrid-2")

    assert _run_files.cost_summary(entries, cost) == {
        "hits": 1,
        "live_calls": 2,
        "total_cost_usd": 0.75,
        "hybrid_cassette_slug": "slug-hybrid-1, slug-hybrid-2",
    }
