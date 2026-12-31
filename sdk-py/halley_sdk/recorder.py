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

The fixture is written to HALLEY_FIXTURES_DIR when a process exits (via atexit).
Every Python process the agent starts loads the shim too. Each keeps the calls it
captures in a file of its own as it captures them, and writes the fixture from the
calls of all of them when it exits: see `_join_recording`.
"""

import atexit
import os
import sys
import tempfile
import time
import uuid
from typing import Any

from halley_sdk import _http, _providers, _run_files
from halley_sdk.canonical import canonical_hash
from halley_sdk.fixture_writer import write_fixture

# ── State ─────────────────────────────────────────────────────────────────

_originals: _http.Originals = {}
_observations: list[dict] = []
_run_id: str = ""
_call_index: int = 0
_patched: bool = False

# Where the calls of this recording are kept. The first process of a recording puts it in the
# environment, for every process it starts.
CALLS_VAR = "HALLEY_RECORD_CALLS"
_TEMP_PREFIX = "halley-record-"
_calls: str = ""
_about: dict = {}  # the recording's run id, and the fixture it writes


def _make_run_id() -> str:
    return uuid.uuid4().hex


# ── Client.send monkey-patch ──────────────────────────────────────────────

def _original_send(self: Any, request: Any, **kwargs) -> Any:
    """Send through the unpatched client of the library the request comes from."""
    return _originals[(_http.library_of(request), _http.SYNC)](self, request, **kwargs)


async def _original_send_async(self: Any, request: Any, **kwargs) -> Any:
    """The async counterpart of _original_send."""
    return await _originals[(_http.library_of(request), _http.ASYNC)](self, request, **kwargs)


# The provider's base URLs, read again when the environment's text for them changes.
_provider = _providers.Current()


def _request_body(request: Any) -> dict | None:
    """The JSON body of a POST to the provider, or None for a request to leave alone.

    A request to the provider that is not a JSON POST is sent, and the shim says it is not
    recorded: a replay will not hold it.
    """
    to_provider = _provider.get().takes(request.url)
    if not to_provider and not _providers.guessed(request.method, request.url):
        return None
    body = _http.read_json(request, "content") if request.method == "POST" else None
    if body is None and to_provider:
        _providers.say(f"[halley-shim] {request.method} {request.url} is not a JSON POST: not recorded")
    return body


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
    _keep(obs)
    match_key = canonical_hash(request_body)
    print(
        f"[halley-shim] captured call #{_call_index}: "
        f"{model} {operation} "
        f"({input_tokens}+{output_tokens} tokens, "
        f"{ended_at_ms - started_at_ms}ms, "
        f"match_key={match_key[:16]}...)"
    )
    _call_index += 1


def _keep(obs: dict) -> None:
    """Put a captured call in the recording. The agent's call has been answered by now, so
    nothing here may fail it: a call that cannot be kept is reported instead."""
    if not _calls:
        print(f"[halley-shim] call #{_call_index} is not recorded: {_why_not_recording}", flush=True)
        return
    try:
        _run_files.append_recorded(_calls, obs)
    except FileNotFoundError:
        print(
            f"[halley-shim] call #{_call_index} is not in the recording: "
            f"every other process of it has exited, and its fixture is written",
            flush=True,
        )
    except Exception as error:
        print(f"[halley-shim] call #{_call_index} is not in the recording: {error!r}", file=sys.stderr, flush=True)


# ── One recording, many processes ────────────────────────────────────────

_why_not_recording = ""


def _asked() -> dict:
    """The fixture this process is asked to write, as its environment names it."""
    return {
        "fixtures_dir": os.path.abspath(os.environ.get("HALLEY_FIXTURES_DIR", "halley/fixtures")),
        "slug": os.environ.get("HALLEY_FIXTURE_SLUG"),
    }


def _join_recording() -> str:
    """Where this recording keeps its calls, or "" when this process records none.

    Every Python process the agent starts loads the shim. If each wrote a fixture of its own
    calls, the fixture would hold the calls of whichever exited last. So the processes share
    one recording. The first to load the shim makes a private directory for the calls, and
    names it in the environment, which the processes it starts inherit. Each joins it, adds
    the calls it captures, and writes the fixture from all of them when it leaves.

    A process asked for another fixture, by its own HALLEY_FIXTURES_DIR or HALLEY_FIXTURE_SLUG,
    starts a recording of its own, for the processes it starts. So does a process given no
    recording. A process whose recording has ended, because every other process of it has
    exited, records nothing: its fixture is written, and would lose calls if written again.
    """
    global _why_not_recording
    calls = os.environ.get(CALLS_VAR)
    if calls:
        about = _run_files.about_recording(calls)
        if about is not None and about["asked"] == _asked():
            if _run_files.join_recording(calls):
                return calls
            about = None  # it ended while this process joined
        if about is None:
            _why_not_recording = "every other process of its recording has exited, and its fixture is written"
            return ""
    calls = os.path.join(tempfile.mkdtemp(prefix=_TEMP_PREFIX), "calls")
    slug = _asked()["slug"] or f"record-{_run_id[:8]}"
    _run_files.start_recording(calls, {"asked": _asked(), "slug": slug, "run_id": _run_id})
    _run_files.join_recording(calls)
    os.environ[CALLS_VAR] = calls
    return calls


# ── Patch / unpatch ──────────────────────────────────────────────────────

def patch() -> None:
    """Activate RECORD mode: monkey-patch Client.send."""
    global _originals, _run_id, _call_index, _patched, _observations, _calls, _about

    if _patched:
        return

    _originals = _http.patch_send(_patched_send, _patched_send_async)
    _run_id = _make_run_id()
    _call_index = 0
    _observations = []
    _calls = _join_recording()
    _about = _run_files.about_recording(_calls) if _calls else {}
    _patched = True

    atexit.register(_on_exit)
    # After patching: a report that cannot be printed must not leave the agent unpatched.
    _provider.get()
    print(f"[halley-shim] RECORD mode active (run_id={_run_id[:16]}...)")


def unpatch() -> None:
    """Deactivate RECORD mode: restore the original Client.send."""
    global _patched
    if not _patched:
        return
    _http.restore_send(_originals)
    _patched = False


def _on_exit() -> None:
    """At process exit: leave the recording, and write its fixture.

    A process writes the fixture from the calls of every process of the recording. The last
    to leave removes the recording's directory, once the fixture is written. A forked child
    leaves too, if it runs its exit handlers.
    """
    if not _calls:
        return

    def write(observations: list[dict]) -> None:
        # One run, whichever process made each call. A span id was the call's number in its
        # own process; `write_fixture` numbers the calls afresh, in their order in the recording.
        for obs in observations:
            obs["run_id"] = _about["run_id"]
            del obs["span_id"]
        write_fixture(
            slug=_about["slug"],
            observations=observations,
            fixtures_dir=_about["asked"]["fixtures_dir"],
            run_name=_about["slug"],
        )

    try:
        calls, ended = _run_files.leave_recording(_calls, write)
    except Exception:
        print(
            f"[halley-shim] the fixture was not written. The calls are kept in {_calls}.d",
            file=sys.stderr,
            flush=True,
        )
        raise
    if ended:
        made = os.path.dirname(_calls)
        if os.path.basename(made).startswith(_TEMP_PREFIX):
            try:
                os.rmdir(made)
            except OSError:
                pass  # not empty, or not there: it is not this process's to remove
        if not calls:
            print("[halley-shim] no observations captured — skipping fixture write.")
