"""A replay that served nothing fails, whatever invariants the fixture carries."""

import json

from halley_sdk import _run_files
from halley_sdk.ci_runner import evaluate_fixture


def _evaluate(tmp_path, observations: list, served: list) -> dict[str, bool]:
    """Evaluate a fixture with no invariants; return each result's name and outcome."""
    fixture = tmp_path / "no-invariants.json"
    fixture.write_text(json.dumps({"observations": observations, "invariants": {}}))
    served_path = str(tmp_path / "served.json")
    _run_files.mark_active(served_path)
    for entry in served:
        _run_files.append_served(served_path, entry)
    rows = evaluate_fixture(str(fixture), served_path)
    assert {row["fixture_slug"] for row in rows} == {"no-invariants"}
    return {row["invariant_name"]: row["passed"] for row in rows}


def test_a_replay_that_served_nothing_fails(tmp_path):
    results = _evaluate(tmp_path, observations=[{"index": 0}, {"index": 1}], served=[])

    assert results["replay.calls_served"] is False


def test_a_replay_that_served_calls_adds_no_result(tmp_path):
    results = _evaluate(tmp_path, observations=[{"index": 0}], served=[{"operation": "chat"}])

    assert "replay.calls_served" not in results
    assert all(results.values())


def test_an_empty_cassette_adds_no_result(tmp_path):
    results = _evaluate(tmp_path, observations=[], served=[])

    assert "replay.calls_served" not in results
