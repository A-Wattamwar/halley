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

At process exit (via atexit), the captured observations are written as
a v1 fixture to HALLEY_FIXTURES_DIR.
"""

import atexit
import os
import time
import uuid
from typing import Any

from halley_sdk import _http
from halley_sdk.canonical import canonical_hash
from halley_sdk.fixture_writer import write_fixture

# ── State ─────────────────────────────────────────────────────────────────

_originals: _http.Originals = {}
_observations: list[dict] = []
_run_id: str = ""
_call_index: int = 0
_patched: bool = False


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
    match_key = canonical_hash(request_body)
    print(
        f"[halley-shim] captured call #{_call_index}: "
        f"{model} {operation} "
        f"({input_tokens}+{output_tokens} tokens, "
        f"{ended_at_ms - started_at_ms}ms, "
        f"match_key={match_key[:16]}...)"
    )
    _call_index += 1


# ── Patch / unpatch ──────────────────────────────────────────────────────

def patch() -> None:
    """Activate RECORD mode: monkey-patch Client.send."""
    global _originals, _run_id, _call_index, _patched, _observations

    if _patched:
        return

    _originals = _http.patch_send(_patched_send, _patched_send_async)
    _run_id = _make_run_id()
    _call_index = 0
    _observations = []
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
    """Write the fixture at process exit."""
    if not _observations:
        print("[halley-shim] no observations captured — skipping fixture write.")
        return

    fixtures_dir = os.environ.get("HALLEY_FIXTURES_DIR", "halley/fixtures")
    slug = os.environ.get("HALLEY_FIXTURE_SLUG", f"record-{_run_id[:8]}")

    write_fixture(
        slug=slug,
        observations=_observations,
        fixtures_dir=fixtures_dir,
        run_name=slug,
    )
