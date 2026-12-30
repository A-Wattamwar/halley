"""
CI runner: evaluate a single fixture's replay results.

Called by the halley CLI after the agent subprocess exits.
Reads the replay results from the shim's output and evaluates invariants.

This module only uses stdlib + halley_sdk.invariants + halley_sdk.schema_inference +
halley_sdk._run_files. It deliberately avoids importing halley_sdk.replayer (which needs
httpx) so it can run in any Python env (e.g. system python3 without httpx installed).
"""

import json
import sys
from pathlib import Path
from typing import Any

from halley_sdk._run_files import cost_summary, load_served
from halley_sdk.invariants import evaluate_invariants


def evaluate_fixture(
    fixture_path: str,
    served_json_path: str,
) -> list[dict[str, Any]]:
    """Evaluate invariants for a single fixture.

    Args:
        fixture_path: Path to the fixture's <slug>.json.
        served_json_path: The HALLEY_SERVED_JSON path the agent ran with. The entries of
            every process that served a call are read from under it.

    Returns:
        List of result dicts for JUnit output.
    """
    return _evaluate(fixture_path, load_served(served_json_path))


def _evaluate(fixture_path: str, served: list[dict] | None) -> list[dict[str, Any]]:
    """Evaluate a fixture against the served entries; None means no shim loaded."""
    # Load fixture directly — no Cassette class needed (avoids httpx dependency).
    with open(fixture_path) as f:
        fixture = json.load(f)

    slug = Path(fixture_path).stem
    invariants: dict = fixture.get("invariants", {})
    observations: list[dict] = fixture.get("observations", [])

    if served is None:
        return [{
            "fixture_slug": slug,
            "invariant_name": "replay",
            "passed": False,
            "message": "no served entries were written: the shim did not activate",
            "time_s": 0.0,
        }]

    results = evaluate_invariants(
        invariants=invariants,
        served=served,
        cassette_observations=observations,
    )

    rows = [
        {
            "fixture_slug": slug,
            "invariant_name": r.name,
            "passed": r.passed,
            "message": r.message,
            "time_s": 0.0,
        }
        for r in results
    ]
    if observations and not served:
        # A fixture with no invariants would otherwise pass having replayed nothing.
        rows.insert(0, {
            "fixture_slug": slug,
            "invariant_name": "replay.calls_served",
            "passed": False,
            "message": (
                f"the cassette has {len(observations)} observation(s) and the replay served "
                f"none: the agent made no provider call, or sent it through an HTTP client "
                f"the shim does not patch"
            ),
            "time_s": 0.0,
        })
    return rows


if __name__ == "__main__":
    if len(sys.argv) not in (3, 4):
        print(f"Usage: {sys.argv[0]} <fixture.json> <served.json> [<cost.json>]", file=sys.stderr)
        sys.exit(1)
    # Read once, so the results and the cost summary describe the same entries.
    served = load_served(sys.argv[2])
    results = _evaluate(sys.argv[1], served)
    json.dump(results, sys.stdout, indent=2)
    print()
    if len(sys.argv) == 4:
        # The run's cost, for the CLI's hybrid summary. Written after the results, and a
        # failure is only reported: the cost bookkeeping must not hide what the replay was
        # evaluated to.
        try:
            with open(sys.argv[3], "w") as f:
                json.dump(cost_summary(served or [], sys.argv[3]), f)
        except OSError as error:
            print(f"[halley] cost summary not written: {error}", file=sys.stderr)
