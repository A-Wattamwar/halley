"""The shim sees calls made through either HTTP library, sync or async, and pure mode lets
no request reach a provider host.

No test can reach a provider. Clients get a mock transport, which fails the test when a
request should have been answered from the cassette. The name-lookup tests replace the system
resolver first, so a lookup the guard misses fails the test without leaving the machine.
"""

import asyncio
import json
import socket
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from halley_sdk import _http, _run_files, recorder, replayer
from halley_sdk.canonical import canonical_hash

URL = "https://api.openai.com/v1/chat/completions"
REQUEST = {"model": "gpt-4o-mini", "messages": [{"role": "user", "content": "hi"}]}
RECORDED = {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}
CHUNKS = [b"data: {}\n\n", b"data: [DONE]\n\n"]

libraries = pytest.mark.parametrize("name", ["httpx", "httpx2"])
clients = pytest.mark.parametrize("kind", [_http.SYNC, _http.ASYNC])


def _fixture(tmp_path: Path, observations: int = 1) -> str:
    """A v1 fixture holding `observations` copies of REQUEST -> RECORDED."""
    slug = "one-call"
    bodies = tmp_path / slug / "bodies"
    bodies.mkdir(parents=True, exist_ok=True)
    refs = {}
    for key, body in (("input_body_ref", REQUEST), ("output_body_ref", RECORDED)):
        refs[key] = f"bodies/sha256-{canonical_hash(body)}.json"
        (tmp_path / slug / refs[key]).write_text(json.dumps(body))
    fixture = {
        "fixture_format_version": 1,
        "observations": [
            {"index": i, "operation": "chat", "match_key": canonical_hash(REQUEST), **refs}
            for i in range(observations)
        ],
        "invariants": {},
    }
    path = tmp_path / f"{slug}.json"
    path.write_text(json.dumps(fixture))
    return str(path)


def _network_reached(request):
    raise AssertionError(f"the shim let {request.url} through to the transport")


def _answers(lib, **response):
    """A transport that answers every request with the given response."""
    return lib.MockTransport(lambda request: lib.Response(200, **response))


def _call(lib, kind, transport, method="POST", url=URL, **request):
    """Send one request through a real client of the given kind; return the response."""
    if method == "POST" and not request:
        request = {"json": REQUEST}
    if kind == _http.SYNC:
        with lib.Client(transport=transport) as client:
            return client.request(method, url, **request)

    async def run():
        async with lib.AsyncClient(transport=transport) as client:
            return await client.request(method, url, **request)

    return asyncio.run(run())


def _stream(lib, kind):
    """POST with a streamed response, as `stream=True` gives; return the bytes the caller reads."""
    if kind == _http.SYNC:
        with lib.Client(transport=_answers(lib, content=iter(CHUNKS))) as client:
            with client.stream("POST", URL, json=REQUEST) as response:
                return b"".join(response.iter_bytes())

    async def chunks():
        for chunk in CHUNKS:
            yield chunk

    async def run():
        async with lib.AsyncClient(transport=_answers(lib, content=chunks())) as client:
            async with client.stream("POST", URL, json=REQUEST) as response:
                return b"".join([chunk async for chunk in response.aiter_bytes()])

    return asyncio.run(run())


def _spy(lib, kind, calls: list):
    """A stand-in for a library's original send that notes the call and answers RECORDED."""
    def send(self, request, **kwargs):
        calls.append(type(self).__name__)
        return lib.Response(200, json=RECORDED, request=request)

    async def send_async(self, request, **kwargs):
        return send(self, request, **kwargs)

    return send if kind == _http.SYNC else send_async


@pytest.fixture
def replay(tmp_path, monkeypatch):
    """Start a replay of the one-call fixture in the given mode; stop it afterwards."""
    for variable in ("HALLEY_SERVED_JSON", "HALLEY_COST_JSON", "OPENAI_BASE_URL", "HALLEY_PROVIDER_BASE_URLS"):
        monkeypatch.delenv(variable, raising=False)

    def start(mode: str = "pure", observations: int = 1) -> None:
        with patch("atexit.register"):
            replayer.patch(_fixture(tmp_path, observations), mode=mode)

    yield start
    replayer.unpatch()


@pytest.fixture
def record(tmp_path, monkeypatch):
    # The recording this process starts goes under the test's own directory.
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    monkeypatch.delenv(recorder.CALLS_VAR, raising=False)
    for variable in ("OPENAI_BASE_URL", "HALLEY_PROVIDER_BASE_URLS"):
        monkeypatch.delenv(variable, raising=False)
    with patch("atexit.register"):
        recorder.patch()
    yield
    recorder.unpatch()
    recorder._observations.clear()
    _run_files._forget_memberships()


def _recorded() -> list:
    return [(o["input_body"], o["output_body"]) for o in recorder._observations]


# ── Interception on every client ─────────────────────────────────────────


@libraries
@clients
def test_replay_serves_a_real_client(name, kind, replay):
    lib = pytest.importorskip(name)
    replay()

    response = _call(lib, kind, lib.MockTransport(_network_reached))

    assert isinstance(response, lib.Response)
    assert response.json() == RECORDED
    assert [entry["source"] for entry in replayer.get_served()] == ["cassette"]


@libraries
@clients
def test_record_captures_a_real_client(name, kind, record):
    lib = pytest.importorskip(name)

    _call(lib, kind, _answers(lib, json=RECORDED))

    assert _recorded() == [(REQUEST, RECORDED)]


@libraries
@clients
def test_hybrid_miss_goes_live_and_is_recorded(name, kind, replay):
    lib = pytest.importorskip(name)
    replay("hybrid", observations=0)

    response = _call(lib, kind, _answers(lib, json=RECORDED))

    assert response.json() == RECORDED
    assert [(e["source"], e["output_body"]) for e in replayer.get_live_calls()] == [("live", RECORDED)]


@libraries
@clients
def test_a_live_call_uses_the_original_send_of_its_own_library(name, kind, replay):
    lib = pytest.importorskip(name)
    replay("hybrid", observations=0)
    calls = []

    with patch.dict(replayer._originals, {(name, kind): _spy(lib, kind, calls)}):
        response = _call(lib, kind, lib.MockTransport(_network_reached))

    assert calls == [kind]
    assert response.json() == RECORDED


@libraries
@clients
def test_a_recorded_call_uses_the_original_send_of_its_own_library(name, kind, record):
    lib = pytest.importorskip(name)
    calls = []

    with patch.dict(recorder._originals, {(name, kind): _spy(lib, kind, calls)}):
        _call(lib, kind, lib.MockTransport(_network_reached))

    assert calls == [kind]
    assert _recorded() == [(REQUEST, RECORDED)]


@libraries
def test_send_is_restored(name):
    lib = pytest.importorskip(name)
    before = (lib.Client.send, lib.AsyncClient.send)

    originals = _http.patch_send(lambda *a, **k: None, lambda *a, **k: None)
    assert lib.Client.send is not before[0]
    assert lib.AsyncClient.send is not before[1]
    _http.restore_send(originals)

    assert (lib.Client.send, lib.AsyncClient.send) == before


@libraries
def test_a_request_subclass_resolves_to_its_library(name):
    lib = pytest.importorskip(name)

    class TracedRequest(lib.Request):
        pass

    assert _http.library_of(TracedRequest("GET", URL)) == name


# ── Requests the cassette cannot answer ──────────────────────────────────


@libraries
@clients
@pytest.mark.parametrize("request_", [{"method": "GET"}, {"method": "POST", "files": {"file": b"audio"}}],
                         ids=["get", "multipart"])
def test_pure_mode_fails_a_provider_request_it_cannot_answer(name, kind, request_, replay):
    lib = pytest.importorskip(name)
    replay()

    with pytest.raises(SystemExit) as exit_:
        _call(lib, kind, lib.MockTransport(_network_reached), **request_)

    assert exit_.value.code == 78
    assert "is not a JSON POST" in replayer.get_miss_errors()[0]


@libraries
@clients
def test_pure_mode_forwards_requests_to_other_hosts(name, kind, replay):
    lib = pytest.importorskip(name)
    replay()

    response = _call(lib, kind, _answers(lib, text="page"), method="GET",
                     url="https://docs.invalid/guides/openai-quickstart")

    assert response.text == "page"


@libraries
@clients
def test_hybrid_mode_forwards_a_provider_request_it_cannot_record(name, kind, replay):
    lib = pytest.importorskip(name)
    replay("hybrid")

    response = _call(lib, kind, _answers(lib, json={"data": []}), method="GET",
                     url="https://api.openai.com/v1/models")

    assert response.json() == {"data": []}
    assert replayer.get_served() == []


@pytest.mark.parametrize("host, expected", [
    ("api.openai.com", True),
    ("API.OpenAI.com.", True),
    (b"api.openai.com", True),
    ("my-resource.openai.azure.com", True),
    ("openaipublic.blob.core.windows.net", False),
    ("openai.invalid", False),
    ("localhost", False),
    (None, False),
])
def test_provider_hosts(host, expected):
    assert replayer._is_provider_host(host) is expected


@libraries
@clients
def test_record_forwards_a_streamed_response_uncaptured(name, kind, record):
    lib = pytest.importorskip(name)

    assert _stream(lib, kind) == b"".join(CHUNKS)
    assert _recorded() == []


@libraries
@clients
def test_hybrid_miss_leaves_a_streamed_response_to_the_caller(name, kind, replay):
    lib = pytest.importorskip(name)
    replay("hybrid", observations=0)

    assert _stream(lib, kind) == b"".join(CHUNKS)
    assert [e["output_body"] for e in replayer.get_live_calls()] == [{}]


@libraries
def test_record_forwards_a_multipart_request_uncaptured(name, record):
    lib = pytest.importorskip(name)

    response = _call(lib, _http.SYNC, _answers(lib, json=RECORDED), files={"file": b"audio"})

    assert response.json() == RECORDED
    assert _recorded() == []


def test_a_response_from_outside_the_libraries_does_not_break_recording(record):
    """Another tool may replace `send` too and hand back its own response object."""
    foreign = SimpleNamespace(text="not json")

    recorder._capture(REQUEST, foreign, started_at_ms=0)

    assert _recorded() == [(REQUEST, None)]


# ── Name resolution guard ────────────────────────────────────────────────


@pytest.fixture
def no_system_resolver(monkeypatch):
    """Fail the test if a name lookup gets past the guard."""
    def system_resolver(*args, **kwargs):
        raise AssertionError(f"the lookup of {args[0]} reached the system resolver")

    monkeypatch.setattr(socket, "getaddrinfo", system_resolver)


def test_pure_mode_refuses_to_resolve_a_provider_host(no_system_resolver, replay, capsys):
    replay()

    with pytest.raises(socket.gaierror, match="refused to resolve api.openai.com"):
        socket.getaddrinfo("api.openai.com", 443)
    with pytest.raises(socket.gaierror, match="refused to resolve api.openai.com"):
        socket.getaddrinfo(b"api.openai.com", 443)

    replayer._finish()
    assert "refused 2 name lookup(s) for api.openai.com" in capsys.readouterr().out


def test_other_hosts_resolve_through_the_original(replay):
    replay()

    with patch.object(replayer, "_original_getaddrinfo", return_value="resolved") as original:
        assert socket.getaddrinfo("openaipublic.blob.core.windows.net", 443) == "resolved"

    original.assert_called_once_with("openaipublic.blob.core.windows.net", 443)


def test_resolution_guard_is_pure_only_and_removed(replay):
    original = socket.getaddrinfo

    replay("hybrid")
    assert socket.getaddrinfo is original
    replayer.unpatch()

    replay("pure")
    assert socket.getaddrinfo is not original
    replayer.unpatch()
    assert socket.getaddrinfo is original


def test_the_guard_is_installed_when_no_library_can_be_patched(replay, capsys):
    with patch.object(_http, "LIBRARIES", ("not_installed_a", "not_installed_b")):
        replay()

    assert replayer._originals == {}
    assert socket.getaddrinfo is replayer._guarded_getaddrinfo
    assert "none of not_installed_a, not_installed_b is installed" in capsys.readouterr().out


# ── Real processes ───────────────────────────────────────────────────────


def _run(script: str, **env: str) -> subprocess.CompletedProcess:
    env = {"PATH": "", "PYTHONPATH": str(Path(__file__).resolve().parents[1]), **env}
    return subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, env=env)


def test_a_library_the_shim_does_not_patch_is_stopped_in_pure_mode(tmp_path):
    """urllib is not patched. The system resolver is replaced first, so no lookup is made."""
    done = _run(
        "import socket\n"
        "def system_resolver(*args, **kwargs):\n"
        "    raise socket.gaierror('the lookup reached the system resolver')\n"
        "socket.getaddrinfo = system_resolver\n"
        "import halley_sdk.auto\n"
        "import urllib.request, urllib.error\n"
        "try:\n"
        "    urllib.request.urlopen('https://api.openai.com/v1/chat/completions', data=b'{}', timeout=5)\n"
        "except urllib.error.URLError as error:\n"
        "    print('agent saw:', error.reason)\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert "agent saw:" in done.stdout
    assert "halley pure replay refused to resolve api.openai.com" in done.stdout
    assert "refused 1 name lookup(s) for api.openai.com" in done.stdout


def test_a_process_that_makes_no_call_exits_normally(tmp_path):
    """Every Python child of the agent inherits the shim; one that calls no provider is not a failure."""
    done = _run("import halley_sdk.auto; print('child ran')", HALLEY_REPLAY=_fixture(tmp_path))

    assert done.returncode == 0
    assert "child ran" in done.stdout


def test_a_pure_miss_exits_78_in_a_real_process(tmp_path):
    done = _run(
        "import halley_sdk.auto, httpx\n"
        "transport = httpx.MockTransport(lambda request: httpx.Response(500))\n"
        "httpx.Client(transport=transport).post('https://api.openai.com/v1/chat/completions', json={'other': 1})\n",
        HALLEY_REPLAY=_fixture(tmp_path),
    )

    assert done.returncode == 78
    assert "REPLAY MISS at call #0" in done.stdout
