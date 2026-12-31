"""
Halley REPLAY mode shim (pure and hybrid) for the OpenAI Python SDK.

Patches `send` on the sync and async clients of httpx and httpx2 (see
`_http.py`), the same interception point as RECORD mode.

Pure mode (default):
  On each intercepted call, computes D22 match_key, looks up the cassette
  via ordinal per-key cursor. HIT → synthetic response, no network call.
  MISS → the run ends with exit 78 and a clear error, whichever thread made the
  call. $0 cost guaranteed.
  Any other request to a provider host through a patched client is a MISS
  too. Name resolution of a provider host is refused, so a request from a
  library the shim does not patch fails before it connects.

Hybrid mode (HALLEY_HYBRID=1 or HALLEY_MODE=hybrid):
  HIT → served from cassette ($0).
  MISS → real live call to the provider, response recorded as a new
         cassette version for diffing. Reports live-call count + cost.

Both modes keep the served entries for invariant evaluation: each call is written under
HALLEY_SERVED_JSON as it is served, in a file of this process's own (see `_run_files.py`).
"""

import atexit
import json
import os
import socket
import sys
import threading
import time
import traceback
from collections import defaultdict
from pathlib import Path
from typing import Any

from halley_sdk import _http, _providers, _run_files
from halley_sdk.canonical import canonical_hash
from halley_sdk.schema_inference import compute_span_cost


class ReplayMiss(Exception):
    """Raised in pure mode when no cassette match exists."""


# ── Cassette ──────────────────────────────────────────────────────────────

class Cassette:
    """Loaded v1 fixture with ordinal cursor per match_key."""

    def __init__(self, fixture_path: str):
        self.fixture_path = fixture_path
        with open(fixture_path) as f:
            self.fixture = json.load(f)

        self.observations: list[dict] = self.fixture.get("observations", [])
        self.invariants: dict = self.fixture.get("invariants", {})
        self.slug = Path(fixture_path).stem

        # Build ordinal lookup: match_key → [obs indices in order].
        self._key_to_indices: dict[str, list[int]] = defaultdict(list)
        for obs in self.observations:
            mk = obs.get("match_key", "")
            if mk:
                self._key_to_indices[mk].append(obs["index"])

        # Per-key cursor: how many times each key has been consumed.
        self._cursors: dict[str, int] = defaultdict(int)

        # Resolve the fixture's parent dir for body file loading.
        self._fixture_dir = Path(fixture_path).parent

    def lookup(self, match_key: str) -> dict | None:
        """Find the next observation for this match_key (ordinal cursor).

        Returns the observation dict or None if exhausted/missing.
        """
        indices = self._key_to_indices.get(match_key, [])
        cursor = self._cursors[match_key]
        if cursor >= len(indices):
            return None
        obs_index = indices[cursor]
        self._cursors[match_key] = cursor + 1
        return self.observations[obs_index]

    def load_body(self, body_ref: str | None) -> Any:
        """Load a body file by its ref path.

        Handles two ref styles produced by different writers:
          - Short form (shim recorder): "bodies/sha256-<h>.json"
            → resolved relative to <fixtures_dir>/<slug>/
          - Long form (worker, tests):  "halley/fixtures/<slug>/bodies/sha256-<h>.json"
            → resolved by stripping "halley/fixtures/" prefix and joining to fixtures_dir
        """
        if not body_ref:
            return None
        ref_path = Path(body_ref)
        slug_dir = self._fixture_dir / self.slug
        candidates: list[Path] = [
            # Long form: strip the "halley/fixtures/" repo-root prefix.
            self._fixture_dir / ref_path.relative_to("halley/fixtures")
            if str(ref_path).startswith("halley/fixtures")
            else None,  # type: ignore[arg-type]
            slug_dir / ref_path,       # short form: <fixtures_dir>/<slug>/bodies/…
            self._fixture_dir / ref_path,  # fallback
            Path(body_ref),            # absolute path
        ]
        for bp in candidates:
            if bp is not None and bp.exists():
                with open(bp) as f:
                    return json.load(f)
        return None


# ── Module-level state ────────────────────────────────────────────────────

_originals: _http.Originals = {}
_original_getaddrinfo: Any = None
_blocked: list[str] = []        # provider hosts pure mode refused to resolve
_cassette: Cassette | None = None
_mode: str = "pure"  # "pure" or "hybrid"
_served: list[dict] = []        # all served entries (hits + live misses)
_live_calls: list[dict] = []    # hybrid: only the live-call entries
_call_index: int = 0
_patched: bool = False
_miss_errors: list[str] = []
_written: bool = False

# The process's main thread when the shim loads. A child forked from it keeps it. A child forked
# from any other thread has that thread as its main thread, and is still in its function.
_main_thread_at_load = threading.main_thread()

# The classes `threading` gives a main thread and a thread it did not start. Neither runs in
# `threading`'s own start-up code, so no `threading.excepthook` sees what such a thread raises.
_NOT_STARTED_BY_THREADING = tuple(
    cls for cls in (getattr(threading, "_MainThread", None), getattr(threading, "_DummyThread", None))
    if isinstance(cls, type)
)
# The `SystemExit` raised in a child forked from a thread, for the hook that ends the child.
_ending: SystemExit | None = None

# Irreversible tool config: set from env HALLEY_IRREVERSIBLE_TOOLS (comma-sep)
_irreversible_tools: set[str] = set()


# The provider's base URLs, read again when the environment's text for them changes.
_provider = _providers.Current()


def _to_provider(request: Any) -> bool:
    """Whether a request goes to the provider: its URL is under one of the provider's base URLs."""
    return _provider.get().takes(request.url)


def _parse_request_body(request: Any) -> dict | None:
    return _http.read_json(request, "content")


def _is_provider_host(host: Any) -> bool:
    """True for the hosts that serve OpenAI's own API, and Azure's."""
    return _providers.is_provider_host(host)


def _end_run(status: int, message: str) -> None:
    """Report `message` and the replay, then end the run with `status`, whichever thread this is.

    In the main thread this is `sys.exit`: the agent's `finally` blocks and exit handlers run.
    In any other thread `SystemExit` ends that thread alone. The run would carry on without
    the answer and exit 0, or wait for the thread for ever. So the process is ended at once
    from there: the standard streams are flushed, and nothing else of the agent's runs.

    A child forked from a thread is still in the thread's function, though Python makes the
    thread the child's main thread. `SystemExit` that reaches the end of that function ends the
    child with 0. So the shim raises it, for code that passes it on, as `ProcessPoolExecutor`
    passes it to the process that waits for the result, and ends the child with `status` if it
    reaches the end of the thread: see `_raise_in_forked_thread`. A child forked from a thread
    `threading` did not start is ended at once, as a thread is.

    An exception ends a thread alone as well. So from a thread the process is ended whatever
    the report does: a standard output that is closed, or a hybrid cassette that cannot be
    written, is told on the standard error if it can be, and the status is the same.
    """
    current = threading.current_thread()
    if current is threading.main_thread() and not isinstance(current, _NOT_STARTED_BY_THREADING):
        _raise_in_forked_thread(status, message)
    if current is _main_thread_at_load:
        _report_end(message)
        sys.exit(status)
    try:
        _report_end_safely(message)
    finally:
        os._exit(status)


def _report_end_safely(message: str) -> None:
    """Report, and flush the standard streams, whatever either does."""
    try:
        _report_end(message)
    except Exception:
        traceback.print_exc()
    _flush_streams()


def _flush_streams() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            # A stream that is closed, or is not there, must not keep the run alive.
            pass


def _raise_in_forked_thread(status: int, message: str) -> None:
    """Raise `SystemExit(status)` in a child forked from a thread, and end the child with
    `status` if it reaches the end of the thread.

    `threading` hands what ends a thread's function to `threading.excepthook`, which ignores
    `SystemExit`. The hook is wrapped here, in the child only: it ends the child, with the
    standard streams flushed, when it is given the `SystemExit` raised here. The agent's
    `finally` blocks run on the way. Its exit handlers do not, as they did not before.
    """
    global _ending
    _report_end_safely(message)
    _ending = SystemExit(status)
    previous = threading.excepthook
    if not getattr(previous, "_ends_forked_thread", False):

        def end_forked_thread(args: Any) -> None:
            if _ending is not None and args.exc_value is _ending:
                _flush_streams()
                os._exit(_ending.code)
            previous(args)

        end_forked_thread._ends_forked_thread = True
        threading.excepthook = end_forked_thread
    raise _ending


def _report_end(message: str) -> None:
    """Print why the run ends, then the replay's report."""
    print(message, flush=True)
    _miss_errors.append(message)
    _finish()


def _fail_pure(reason: str) -> None:
    """End a pure replay on a provider request the cassette cannot answer."""
    _end_run(78, f"[halley-shim] REPLAY MISS at call #{_call_index}: {reason}. Pure mode — failing.")


def _check_irreversible_tool(request_body: dict) -> None:
    """Guard: refuse live call if tools in the request are marked irreversible."""
    if not _irreversible_tools:
        return
    tools = request_body.get("tools", [])
    for tool in tools:
        name = (tool.get("function") or {}).get("name") or tool.get("name", "")
        if name in _irreversible_tools:
            _end_run(
                79,  # EX_DATAERR-adjacent, distinct from pure-miss (78)
                f"[halley-shim] IRREVERSIBLE TOOL GUARD: tool '{name}' is marked "
                f"irreversible and this call is a cassette miss in hybrid mode. "
                f"Pass --allow-irreversible to permit live calls for irreversible tools.",
            )


def _keep(entry: dict) -> None:
    """Hold a served entry, and write it out now.

    Written as it is served, not at exit: the process may be killed, or may still be running
    when the run is evaluated.
    """
    _served.append(entry)
    served_path = os.environ.get("HALLEY_SERVED_JSON")
    if served_path:
        _run_files.append_served(served_path, entry)


# ── Interceptor ──────────────────────────────────────────────────────────

def _original_send(self: Any, request: Any, **kwargs) -> Any:
    """Send through the unpatched client of the library the request comes from."""
    return _originals[(_http.library_of(request), _http.SYNC)](self, request, **kwargs)


async def _original_send_async(self: Any, request: Any, **kwargs) -> Any:
    """The async counterpart of _original_send."""
    return await _originals[(_http.library_of(request), _http.ASYNC)](self, request, **kwargs)


def _replay_send(self: Any, request: Any, **kwargs) -> Any:
    """Intercept requests: serve from cassette (HIT) or handle miss."""
    response, live = _before_send(request)
    if response is not None:
        return response
    response = _original_send(self, request, **kwargs)
    if live is not None:
        _after_live(live, response)
    return response


async def _replay_send_async(self: Any, request: Any, **kwargs) -> Any:
    """The async counterpart of _replay_send."""
    response, live = _before_send(request)
    if response is not None:
        return response
    response = await _original_send_async(self, request, **kwargs)
    if live is not None:
        _after_live(live, response)
    return response


def _before_send(request: Any) -> tuple[Any, dict | None]:
    """Decide what to do with a request before it is sent.

    Returns (response, live). A response is the cassette's answer: return it and send
    nothing. Otherwise send the request; when `live` is not None it is a hybrid miss,
    and `_after_live` records the provider's answer. A pure miss exits here.

    Only a JSON POST can be answered from a cassette. In pure mode any other request to the
    provider is a miss too: a GET, a multipart upload.
    """
    global _call_index

    to_provider = _to_provider(request)
    if not to_provider and not _providers.guessed(request.method, request.url):
        return None, None
    request_body = _parse_request_body(request) if request.method == "POST" else None
    if request_body is None:
        if _mode == "pure" and to_provider:
            _fail_pure(f"{request.method} {request.url} is not a JSON POST, and only those are recorded")
        return None, None

    match_key = canonical_hash(request_body)
    obs = _cassette.lookup(match_key) if _cassette else None

    # ── HIT ──
    if obs is not None:
        output_body = _cassette.load_body(obs.get("output_body_ref")) or {}
        response_bytes = json.dumps(output_body).encode("utf-8")

        model = request_body.get("model", obs.get("model", ""))
        print(
            f"[halley-shim] REPLAY HIT  #{_call_index}: "
            f"{model} {obs.get('operation', '?')} "
            f"→ cassette obs[{obs['index']}] "
            f"(match_key={match_key[:16]}...)",
            flush=True,
        )

        served_entry = {
            "call_index": _call_index,
            "match_key": match_key,
            "observation_index": obs["index"],
            "source": "cassette",
            "operation": obs.get("operation", ""),
            "model": model,
            "input_tokens": obs.get("input_tokens", 0),
            "output_tokens": obs.get("output_tokens", 0),
            "started_at_ms": int(time.time() * 1000),
            "ended_at_ms": int(time.time() * 1000),
            "duration_ms": 0,
            "input_body": request_body,
            "output_body": output_body,
        }
        _keep(served_entry)
        _call_index += 1

        return _http.response_class(request)(
            status_code=200,
            headers={"content-type": "application/json"},
            content=response_bytes,
            request=request,
        ), None

    # ── MISS ──
    if _mode == "pure":
        _fail_pure(f"match_key={match_key[:16]}... not found in cassette (or cursor exhausted)")

    # ── HYBRID MISS: live call ──
    _check_irreversible_tool(request_body)

    print(
        f"[halley-shim] HYBRID MISS #{_call_index}: "
        f"match_key={match_key[:16]}... → live call",
        flush=True,
    )
    return None, {
        "request_body": request_body,
        "match_key": match_key,
        "started_at_ms": int(time.time() * 1000),
    }


def _after_live(live: dict, live_response: Any) -> None:
    """Record the provider's answer to a hybrid miss."""
    global _call_index

    request_body = live["request_body"]
    match_key = live["match_key"]
    started_at_ms = live["started_at_ms"]
    ended_at_ms = int(time.time() * 1000)

    # A streamed answer cannot be read here without taking it from the caller; it is
    # recorded with an empty body.
    live_body: dict = _http.read_json(live_response, "text") or {}

    model = request_body.get("model", "")
    usage = live_body.get("usage", {})
    input_tokens = usage.get("prompt_tokens", 0)
    output_tokens = usage.get("completion_tokens", 0)
    cost = compute_span_cost(input_tokens, output_tokens, model)

    print(
        f"[halley-shim] HYBRID LIVE  #{_call_index}: {model} "
        f"({input_tokens}+{output_tokens} tokens, ${cost:.6f})",
        flush=True,
    )

    live_entry = {
        "call_index": _call_index,
        "match_key": match_key,
        "observation_index": None,
        "source": "live",
        "operation": "chat",
        "model": model,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "started_at_ms": started_at_ms,
        "ended_at_ms": ended_at_ms,
        "duration_ms": ended_at_ms - started_at_ms,
        "cost_usd": cost,
        "input_body": request_body,
        "output_body": live_body,
    }
    _keep(live_entry)
    _live_calls.append(live_entry)
    _call_index += 1


# ── Name resolution guard (pure mode) ─────────────────────────────────────

def _guarded_getaddrinfo(host: Any, *args, **kwargs) -> Any:
    """Refuse to resolve the provider's host.

    In pure mode a patched client never sends to the provider: it answers from the cassette or
    the run ends as a miss. A lookup of the provider's host therefore comes from an HTTP library
    the shim does not patch. A configured base with no path has its host refused for its
    port only.
    """
    if _provider.get().resolves(host, args[0] if args else kwargs.get("port")):
        name = host.decode("ascii", "replace") if isinstance(host, bytes) else host
        _blocked.append(name)
        raise socket.gaierror(
            socket.EAI_FAIL,
            f"halley pure replay refused to resolve {name}: "
            f"the request did not pass through a patched HTTP client",
        )
    return _original_getaddrinfo(host, *args, **kwargs)


# ── Patch / unpatch ──────────────────────────────────────────────────────

def patch(cassette_path: str, mode: str = "pure") -> None:
    """Activate REPLAY mode (pure or hybrid) with the given cassette."""
    global _originals, _cassette, _mode, _call_index, _patched
    global _served, _live_calls, _miss_errors, _written, _irreversible_tools
    global _original_getaddrinfo, _blocked

    if _patched:
        return

    _cassette = Cassette(cassette_path)
    _mode = mode
    _originals = _http.patch_send(_replay_send, _replay_send_async)
    _blocked = []
    if mode == "pure":
        _original_getaddrinfo = socket.getaddrinfo
        socket.getaddrinfo = _guarded_getaddrinfo
    _call_index = 0
    _served = []
    _live_calls = []
    _miss_errors = []
    _written = False
    served_path = os.environ.get("HALLEY_SERVED_JSON")
    if served_path:
        _run_files.mark_active(served_path)

    # Load irreversible tools from env (set by CLI from halley.config.json).
    irreversible_env = os.environ.get("HALLEY_IRREVERSIBLE_TOOLS", "")
    _irreversible_tools = {t.strip() for t in irreversible_env.split(",") if t.strip()}
    _allow_irreversible = os.environ.get("HALLEY_ALLOW_IRREVERSIBLE", "") == "1"
    if _allow_irreversible:
        _irreversible_tools = set()

    _patched = True

    atexit.register(_on_exit)
    # After patching: a report that cannot be printed must not leave the agent unpatched.
    _provider.get()
    print(
        f"[halley-shim] REPLAY mode={mode} active "
        f"(cassette={_cassette.slug}, {len(_cassette.observations)} observations"
        + (f", irreversible_guard={sorted(_irreversible_tools)}" if _irreversible_tools else "")
        + ")",
        flush=True,
    )
    if not _originals:
        print(
            f"[halley-shim] none of {', '.join(_http.LIBRARIES)} is installed: "
            f"no call can be served from the cassette",
            flush=True,
        )


def unpatch() -> None:
    """Deactivate REPLAY mode."""
    global _patched, _original_getaddrinfo
    if not _patched:
        return
    _http.restore_send(_originals)
    if _original_getaddrinfo is not None:
        socket.getaddrinfo = _original_getaddrinfo
        _original_getaddrinfo = None
    _patched = False


def get_served() -> list[dict]:
    return list(_served)


def get_live_calls() -> list[dict]:
    return list(_live_calls)


def get_miss_errors() -> list[str]:
    return list(_miss_errors)


def _finish() -> None:
    """Report the replay and write the hybrid cassette (idempotent)."""
    global _written
    if _written:
        return
    _written = True

    hits = sum(1 for s in _served if s.get("source") == "cassette")
    live = len(_live_calls)
    total_obs = len(_cassette.observations) if _cassette else 0
    total_live_cost = sum(s.get("cost_usd", 0.0) for s in _live_calls)

    print(
        f"[halley-shim] replay done: {hits} hits, {live} live calls, "
        f"{len(_miss_errors)} pure-misses, {total_obs} cassette observations",
        flush=True,
    )
    if live > 0:
        print(
            f"[halley-shim] hybrid live-call cost: ${total_live_cost:.6f} "
            f"({live} call(s))",
            flush=True,
        )
    if _blocked:
        print(
            f"[halley-shim] refused {len(_blocked)} name lookup(s) for "
            f"{', '.join(sorted(set(_blocked)))}: a request to the provider did not pass "
            f"through a patched HTTP client ({_http.patched_names(_originals)}). Nothing was sent.",
            flush=True,
        )

    # Hybrid: write a new cassette version alongside the old.
    if _live_calls and _cassette:
        _write_hybrid_cassette()


def _write_hybrid_cassette() -> None:
    """Write a new versioned cassette for the hybrid run's drifted calls."""
    from halley_sdk.fixture_writer import write_fixture

    if not _cassette:
        return

    # Build a new observation list: cassette hits as-is, live calls as new obs.
    observations = []
    for entry in _served:
        obs = {
            "span_id": f"{entry['call_index']:016X}",
            "parent_span_id": None,
            "operation": entry.get("operation", "chat"),
            "model": entry.get("model", ""),
            "system": "openai",
            "status": "ok",
            "started_at_ms": entry.get("started_at_ms", 0),
            "ended_at_ms": entry.get("ended_at_ms", 0),
            "duration_ms": entry.get("duration_ms", 0),
            "input_tokens": entry.get("input_tokens", 0),
            "output_tokens": entry.get("output_tokens", 0),
            "input_body": entry.get("input_body"),
            "output_body": entry.get("output_body"),
        }
        observations.append(obs)

    # Versioned slug: <original>-hybrid-<timestamp>
    ts = int(time.time())
    new_slug = f"{_cassette.slug}-hybrid-{ts}"
    fixtures_dir = str(_cassette._fixture_dir)

    write_fixture(slug=new_slug, observations=observations, fixtures_dir=fixtures_dir,
                  run_name=f"{_cassette.slug} (hybrid)")

    print(
        f"[halley-shim] hybrid cassette written: {new_slug}.json "
        f"({len(_live_calls)} drifted observation(s) updated)",
        flush=True,
    )

    # Note the new cassette for the cost summary.
    cost_path = os.environ.get("HALLEY_COST_JSON")
    if cost_path:
        _run_files.note_cassette(cost_path, new_slug)


def _on_exit() -> None:
    """atexit handler — report the replay and write the hybrid cassette."""
    _finish()
