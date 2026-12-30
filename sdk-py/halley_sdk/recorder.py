"""
Halley RECORD mode shim for the OpenAI Python SDK.

Patches `send` on the sync and async clients of httpx and httpx2 (see `_http.py`)
and captures each JSON POST to OpenAI with its response as FULL RAW JSON payloads
(not the gen_ai-semantic subset). This is the bit-fidelity capture path described
in D53. Other requests are forwarded untouched. A streamed response is forwarded
and not captured.

Usage (one-line import at the top of the agent):

    import halley_sdk; halley_sdk.patch()

Or set HALLEY_RECORD=1 and import halley_sdk (auto-patches on import
when the env var is set — see __init__.py).

The fixture is written once, to HALLEY_FIXTURES_DIR, by the first process of the
recording when it exits (via atexit). Every Python process that one starts loads
the shim too. Each keeps the calls it captures in a file of its own as it
captures them, and the first process writes the fixture from the calls of all of
them: see `_join_recording`.
"""

import atexit
import os
import tempfile
import time
import uuid
from typing import Any

from halley_sdk import _http, _run_files
from halley_sdk.canonical import canonical_hash
from halley_sdk.fixture_writer import write_fixture

# ── State ─────────────────────────────────────────────────────────────────

_originals: _http.Originals = {}
_observations: list[dict] = []
_run_id: str = ""
_call_index: int = 0
_patched: bool = False

# Where the calls of this recording are kept, and the pid of the process that writes its
# fixture. The first process of a recording puts both in the environment, for every process
# it starts.
CALLS_VAR = "HALLEY_RECORD_CALLS"
FIRST_VAR = "HALLEY_RECORD_FIRST"
_TEMP_PREFIX = "halley-record-"
_calls: str = ""
_first: str = ""


def _make_run_id() -> str:
    return uuid.uuid4().hex


# ── Client.send monkey-patch ──────────────────────────────────────────────

def _original_send(self: Any, request: Any, **kwargs) -> Any:
    """Send through the unpatched client of the library the request comes from."""
    return _originals[(_http.library_of(request), _http.SYNC)](self, request, **kwargs)


async def _original_send_async(self: Any, request: Any, **kwargs) -> Any:
    """The async counterpart of _original_send."""
    return await _originals[(_http.library_of(request), _http.ASYNC)](self, request, **kwargs)


def _request_body(request: Any) -> dict | None:
    """The JSON body of a POST to OpenAI, or None for a request to leave alone."""
    url = str(request.url)
    is_openai = (
        "api.openai.com" in url
        or "openai" in url.lower()
    ) and request.method == "POST"
    if not is_openai:
        return None
    return _http.read_json(request, "content")


def _capture(request_body: dict, response: Any, started_at_ms: int) -> None:
    """Record one call from its raw request body and the provider's response."""
    ended_at_ms = int(time.time() * 1000)

    if not getattr(response, "is_stream_consumed", True):
        # Reading a streamed body here would take it away from the caller.
        print("[halley-shim] streamed response not captured", flush=True)
        return

    _record_observation(
        request_body=request_body,
        response_body=_http.read_json(response, "text"),
        started_at_ms=started_at_ms,
        ended_at_ms=ended_at_ms,
    )


def _patched_send(self: Any, request: Any, **kwargs) -> Any:
    """Forward a request untouched; capture it when it is a call to OpenAI."""
    request_body = _request_body(request)
    if request_body is None:
        return _original_send(self, request, **kwargs)

    started_at_ms = int(time.time() * 1000)
    response = _original_send(self, request, **kwargs)
    _capture(request_body, response, started_at_ms)
    return response


async def _patched_send_async(self: Any, request: Any, **kwargs) -> Any:
    """The async counterpart of _patched_send."""
    request_body = _request_body(request)
    if request_body is None:
        return await _original_send_async(self, request, **kwargs)

    started_at_ms = int(time.time() * 1000)
    response = await _original_send_async(self, request, **kwargs)
    _capture(request_body, response, started_at_ms)
    return response


def _record_observation(
    request_body: dict,
    response_body: dict | None,
    started_at_ms: int,
    ended_at_ms: int,
) -> None:
    """Store a captured observation for later fixture writing."""
    global _call_index

    model = request_body.get("model", "")

    # Extract token usage from raw response.
    usage = (response_body or {}).get("usage", {})
    input_tokens = usage.get("prompt_tokens", 0)
    output_tokens = usage.get("completion_tokens", 0)

    # Determine operation from endpoint / request shape.
    operation = "chat"  # Default; all chat completions calls.

    span_id = f"{_call_index:016X}"

    obs = {
        "run_id": _run_id,
        "span_id": span_id,
        "parent_span_id": None,
        "operation": operation,
        "model": model,
        "system": "openai",
        "status": "ok" if response_body and "error" not in response_body else "error",
        "started_at_ms": started_at_ms,
        "ended_at_ms": ended_at_ms,
        "duration_ms": ended_at_ms - started_at_ms,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "input_body": request_body,
        "output_body": response_body,
    }

    _observations.append(obs)
    try:
        _run_files.append_recorded(_calls, obs)
    except FileNotFoundError:
        print(
            f"[halley-shim] call #{_call_index} is not in the recording: "
            f"process {_first}, which writes the fixture, has exited"
        )
    match_key = canonical_hash(request_body)
    print(
        f"[halley-shim] captured call #{_call_index}: "
        f"{model} {operation} "
        f"({input_tokens}+{output_tokens} tokens, "
        f"{ended_at_ms - started_at_ms}ms, "
        f"match_key={match_key[:16]}...)"
    )
    _call_index += 1


# ── One recording, many processes ────────────────────────────────────────

def _join_recording() -> tuple[str, str]:
    """`(calls, first)`: where this recording keeps its calls, and the pid of its first process.

    Every Python process the agent starts loads the shim. If each wrote the fixture when it
    exited, the fixture would hold the calls of whichever exited last. So one process writes
    it: the first to load the shim. It makes a private directory for the calls, and names the
    directory and itself in the environment, which the processes it starts inherit. Each of
    those only adds its calls to the directory.

    A process that replaces itself with `exec` keeps its pid and its environment, so it is
    still the first, and takes up the directory it made before.
    """
    calls, first = os.environ.get(CALLS_VAR), os.environ.get(FIRST_VAR)
    me = str(os.getpid())
    if calls and first and first != me:
        return calls, first
    if not (calls and first == me and os.path.isdir(f"{calls}.d")):
        calls = os.path.join(tempfile.mkdtemp(prefix=_TEMP_PREFIX), "calls")
        _run_files.start_recording(calls)
        os.environ[CALLS_VAR], os.environ[FIRST_VAR] = calls, me
    return calls, me


# ── Patch / unpatch ──────────────────────────────────────────────────────

def patch() -> None:
    """Activate RECORD mode: monkey-patch Client.send."""
    global _originals, _run_id, _call_index, _patched, _observations, _calls, _first

    if _patched:
        return

    _originals = _http.patch_send(_patched_send, _patched_send_async)
    _run_id = _make_run_id()
    _call_index = 0
    _observations = []
    _calls, _first = _join_recording()
    _patched = True

    atexit.register(_on_exit)
    print(f"[halley-shim] RECORD mode active (run_id={_run_id[:16]}...)")


def unpatch() -> None:
    """Deactivate RECORD mode: restore the original Client.send."""
    global _patched
    if not _patched:
        return
    _http.restore_send(_originals)
    _patched = False


def _on_exit() -> None:
    """At process exit: the first process of the recording writes the fixture.

    Any other process has nothing to do here. Its calls are in the recording's directory
    already. So is a forked child's: it has its parent's memory, and a pid of its own.
    """
    if str(os.getpid()) != _first:
        return

    observations = _run_files.load_recorded(_calls)
    _run_files.end_recording(_calls)
    made = os.path.dirname(_calls)
    if os.path.basename(made).startswith(_TEMP_PREFIX):
        try:
            os.rmdir(made)
        except OSError:
            pass  # not empty, or not there: it is not this process's to remove

    if not observations:
        print("[halley-shim] no observations captured — skipping fixture write.")
        return

    # One run, whichever process made each call. A span id was the call's number in its own
    # process; `write_fixture` numbers the calls afresh, in their order in the recording.
    for obs in observations:
        obs["run_id"] = _run_id
        del obs["span_id"]

    fixtures_dir = os.environ.get("HALLEY_FIXTURES_DIR", "halley/fixtures")
    slug = os.environ.get("HALLEY_FIXTURE_SLUG", f"record-{_run_id[:8]}")

    write_fixture(
        slug=slug,
        observations=observations,
        fixtures_dir=fixtures_dir,
        run_name=slug,
    )
