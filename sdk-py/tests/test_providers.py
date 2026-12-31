"""A provider reached through a base URL of its own: a gateway, a proxy, a model on localhost (#5).

The provider's base URLs are configured, by `OPENAI_BASE_URL` or `HALLEY_PROVIDER_BASE_URLS`,
and every request under one of them is recorded and replayed. No test reaches a network: every
client has a mock transport, and the name-lookup tests replace the system resolver first.
"""

import socket
from unittest.mock import patch

import pytest

from halley_sdk import _providers, recorder, replayer

from .test_http_libraries import (
    RECORDED,
    REQUEST,
    _answers,
    _call,
    _fixture,
    _network_reached,
    _run,
    clients,
    libraries,
)

GATEWAY = "https://llm.example.invalid/v1"  # no "openai" anywhere in it
LOCAL = "http://localhost:8080/v1"


# ── Which URLs are under a base ───────────────────────────────────────────


@pytest.mark.parametrize("url, expected", [
    ("https://llm.example.invalid/v1/chat/completions", True),
    ("https://llm.example.invalid/v1", True),
    ("https://LLM.Example.invalid./v1/models", True),
    ("https://llm.example.invalid:443/v1/models", True),
    ("https://llm.example.invalid/v1beta/models", False),
    ("https://llm.example.invalid/health", False),
    ("http://llm.example.invalid/v1/chat/completions", False),
    ("https://llm.example.invalid:8443/v1/chat/completions", False),
    ("https://other.example.invalid/v1/chat/completions", False),
    ("https://api.openai.com/anything", True),
    ("http://my-resource.openai.azure.com:8080/x", True),
    ("not a url", False),
])
def test_a_url_is_under_a_base_by_scheme_host_port_and_path(url, expected):
    providers = _providers.load({"HALLEY_PROVIDER_BASE_URLS": GATEWAY + "/"})
    assert providers.takes(url) is expected


@pytest.mark.parametrize("url, expected", [
    ("http://localhost:8080/v1/chat/completions", True),
    ("http://localhost:8081/v1/chat/completions", False),
    ("http://localhost/v1/chat/completions", False),
    ("http://127.0.0.1:8080/v1/chat/completions", False),
    ("http://localhost:8080/health", False),
])
def test_a_base_on_localhost_takes_its_port_alone(url, expected):
    assert _providers.load({"OPENAI_BASE_URL": LOCAL}).takes(url) is expected


def test_the_scheme_counts_even_on_the_same_port():
    providers = _providers.load({"HALLEY_PROVIDER_BASE_URLS": "https://llm.example.invalid:8443/v1"})
    assert providers.takes("https://llm.example.invalid:8443/v1/chat/completions")
    assert not providers.takes("http://llm.example.invalid:8443/v1/chat/completions")


def test_a_base_with_no_path_takes_the_whole_host():
    providers = _providers.load({"HALLEY_PROVIDER_BASE_URLS": "http://[::1]:9000"})
    assert providers.takes("http://[::1]:9000/anything/at/all")
    assert not providers.takes("http://[::1]:9001/anything")


def test_both_variables_are_read_and_white_space_separates_urls():
    providers = _providers.load({
        "OPENAI_BASE_URL": f" {LOCAL} ",
        "HALLEY_PROVIDER_BASE_URLS": f"{GATEWAY}\nhttps://b.example.invalid/x  {LOCAL}",
    })
    assert len(providers.bases) == 3
    assert providers.unreadable == ()


@pytest.mark.parametrize("url", ["localhost:8080/v1", "ftp://files.example/", "http://", "http://h:notaport/", "http://h:99999/"])
def test_a_base_that_cannot_be_read_is_reported_and_left_out(url, capsys):
    providers = _providers.load({"HALLEY_PROVIDER_BASE_URLS": url})
    assert providers.bases == ()
    _providers.report(providers)
    assert f"provider base URL {url!r} is not an http or https URL" in capsys.readouterr().out


@pytest.mark.parametrize("host, port, expected", [
    ("localhost", 8080, True),
    ("localhost", "8080", True),
    (b"LOCALHOST.", b"8080", True),
    ("localhost", 8081, False),
    ("localhost", None, False),
    ("localhost", "http", False),
    ("llm.example.invalid", "https", True),
    ("llm.example.invalid", 443, True),
    ("api.openai.com", None, True),
])
def test_a_lookup_is_the_providers_by_host_and_port(host, port, expected):
    providers = _providers.load({"OPENAI_BASE_URL": LOCAL, "HALLEY_PROVIDER_BASE_URLS": GATEWAY})
    assert providers.resolves(host, port) is expected


# ── Replay ────────────────────────────────────────────────────────────────


@pytest.fixture
def replay_under(tmp_path, monkeypatch):
    """Start a pure or hybrid replay of the one-call fixture with the given base URLs."""
    for variable in ("HALLEY_SERVED_JSON", "HALLEY_COST_JSON", "OPENAI_BASE_URL", "HALLEY_PROVIDER_BASE_URLS"):
        monkeypatch.delenv(variable, raising=False)

    def start(mode="pure", **environment):
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        with patch("atexit.register"):
            replayer.patch(_fixture(tmp_path), mode=mode)

    yield start
    replayer.unpatch()


@libraries
@clients
@pytest.mark.parametrize("variable, base", [("HALLEY_PROVIDER_BASE_URLS", GATEWAY), ("OPENAI_BASE_URL", LOCAL)])
def test_pure_mode_answers_a_call_under_a_base_from_the_cassette(name, kind, replay_under, variable, base):
    lib = pytest.importorskip(name)
    replay_under(**{variable: base})

    response = _call(lib, kind, lib.MockTransport(_network_reached), url=f"{base}/chat/completions")

    assert response.json() == RECORDED
    assert [entry["source"] for entry in replayer.get_served()] == ["cassette"]


@libraries
@clients
@pytest.mark.parametrize("variable, base", [("HALLEY_PROVIDER_BASE_URLS", GATEWAY), ("OPENAI_BASE_URL", LOCAL)])
@pytest.mark.parametrize("method, request_", [
    ("POST", {"json": {"other": 1}}),
    ("GET", {}),
    ("POST", {"files": {"file": ("a.jsonl", b"{}")}}),
])
def test_pure_mode_sends_nothing_under_a_base(name, kind, replay_under, variable, base, method, request_):
    lib = pytest.importorskip(name)
    replay_under(**{variable: base})

    with pytest.raises(SystemExit) as exit_:
        _call(lib, kind, lib.MockTransport(_network_reached), method=method, url=f"{base}/models", **request_)

    assert exit_.value.code == 78


@libraries
@clients
@pytest.mark.parametrize("url", [
    "http://localhost:8081/v1/chat/completions",
    "http://localhost:8080/health",
    "http://127.0.0.1:8080/v1/chat/completions",
])
def test_pure_mode_forwards_what_is_not_under_a_base_on_localhost(name, kind, replay_under, url):
    lib = pytest.importorskip(name)
    replay_under(OPENAI_BASE_URL=LOCAL)

    response = _call(lib, kind, _answers(lib, json={"own": "service"}), url=url, json={"other": 1})

    assert response.json() == {"own": "service"}
    assert replayer.get_served() == []


@libraries
@clients
def test_a_post_whose_url_says_openai_is_still_answered_without_a_base(name, kind, replay_under):
    """A base URL given in code, `OpenAI(base_url=...)`, reaches no environment."""
    lib = pytest.importorskip(name)
    replay_under()

    response = _call(lib, kind, lib.MockTransport(_network_reached), url="http://127.0.0.1:9/openai/v1/chat/completions")

    assert response.json() == RECORDED


@libraries
@clients
def test_pure_mode_forwards_a_post_it_cannot_read_whose_url_only_says_openai(name, kind, replay_under):
    """As before base URLs could be configured: the guess stops calls, not uploads."""
    lib = pytest.importorskip(name)
    replay_under()

    response = _call(lib, kind, _answers(lib, json={"uploaded": True}),
                     url="https://files.example.invalid/openai/upload", files={"file": ("a.jsonl", b"{}")})

    assert response.json() == {"uploaded": True}


@libraries
@clients
def test_hybrid_mode_records_a_live_call_under_a_base(name, kind, replay_under):
    lib = pytest.importorskip(name)
    replay_under("hybrid", HALLEY_PROVIDER_BASE_URLS=GATEWAY)

    response = _call(lib, kind, _answers(lib, json={"live": True}), url=f"{GATEWAY}/chat/completions", json={"other": 1})

    assert response.json() == {"live": True}
    assert [entry["source"] for entry in replayer.get_served()] == ["live"]


def test_pure_mode_refuses_a_lookup_of_a_base_for_its_port_alone(replay_under, monkeypatch):
    def system_resolver(host, port, *args, **kwargs):
        return f"resolved {host}:{port}"

    monkeypatch.setattr(socket, "getaddrinfo", system_resolver)
    replay_under(OPENAI_BASE_URL=LOCAL)

    with pytest.raises(socket.gaierror, match="refused to resolve localhost"):
        socket.getaddrinfo("localhost", 8080)
    with pytest.raises(socket.gaierror, match="refused to resolve localhost"):
        socket.getaddrinfo(host="localhost", port=8080)
    assert socket.getaddrinfo("localhost", 8081) == "resolved localhost:8081"
    assert socket.getaddrinfo("localhost", None) == "resolved localhost:None"


def test_the_issues_script_sends_nothing_in_pure_mode(tmp_path):
    """The reproduction in #5, with the gateway's base URL configured."""
    done = _run(
        "import halley_sdk.auto, httpx\n"
        "reached = []\n"
        "def transport(request):\n"
        "    reached.append(str(request.url))\n"
        "    return httpx.Response(200, json={'choices': []})\n"
        "with httpx.Client(transport=httpx.MockTransport(transport)) as client:\n"
        f"    client.post('https://llm.example.invalid/v1/chat/completions', json={REQUEST!r})\n"
        "    print('answered from the cassette', flush=True)\n"
        "    client.get('https://gateway.example.invalid/acct/openai/v1/models')\n"
        "print('reached', reached)\n",
        HALLEY_REPLAY=_fixture(tmp_path),
        HALLEY_PROVIDER_BASE_URLS="https://llm.example.invalid/v1 https://gateway.example.invalid/acct/openai/v1",
    )

    assert "answered from the cassette" in done.stdout
    assert done.returncode == 78
    assert "GET https://gateway.example.invalid/acct/openai/v1/models is not a JSON POST" in done.stdout
    assert "reached" not in done.stdout


# ── Record ────────────────────────────────────────────────────────────────


@pytest.fixture
def record_under(tmp_path, monkeypatch):
    """Start recording in this process with the given base URLs."""
    monkeypatch.setenv("TMPDIR", str(tmp_path))
    monkeypatch.setattr("tempfile.tempdir", None)
    for variable in (recorder.CALLS_VAR, "OPENAI_BASE_URL", "HALLEY_PROVIDER_BASE_URLS"):
        monkeypatch.delenv(variable, raising=False)

    def start(**environment):
        for name, value in environment.items():
            monkeypatch.setenv(name, value)
        with patch("atexit.register"):
            recorder.patch()

    yield start
    recorder.unpatch()
    recorder._observations.clear()
    from halley_sdk import _run_files
    _run_files._forget_memberships()


@libraries
@clients
@pytest.mark.parametrize("variable, base", [("HALLEY_PROVIDER_BASE_URLS", GATEWAY), ("OPENAI_BASE_URL", LOCAL)])
def test_record_captures_a_call_under_a_base(name, kind, record_under, variable, base):
    lib = pytest.importorskip(name)
    record_under(**{variable: base})

    _call(lib, kind, _answers(lib, json=RECORDED), url=f"{base}/chat/completions")

    assert [(o["input_body"], o["output_body"]) for o in recorder._observations] == [(REQUEST, RECORDED)]


@libraries
@clients
def test_record_says_a_request_under_a_base_that_is_not_a_json_post_is_not_recorded(name, kind, record_under, capsys):
    lib = pytest.importorskip(name)
    record_under(OPENAI_BASE_URL=LOCAL)

    _call(lib, kind, _answers(lib, json={"data": []}), method="GET", url=f"{LOCAL}/models")

    assert recorder._observations == []
    assert f"GET {LOCAL}/models is not a JSON POST: not recorded" in capsys.readouterr().out


@libraries
@clients
def test_record_does_not_take_a_get_with_a_json_body_for_a_call(name, kind, record_under, capsys):
    lib = pytest.importorskip(name)
    record_under(OPENAI_BASE_URL=LOCAL)

    _call(lib, kind, _answers(lib, json={"data": []}), method="GET", url=f"{LOCAL}/models", json=REQUEST)

    assert recorder._observations == []
    assert "is not a JSON POST: not recorded" in capsys.readouterr().out


@libraries
@clients
def test_record_leaves_what_is_not_under_a_base_alone(name, kind, record_under, capsys):
    lib = pytest.importorskip(name)
    record_under(OPENAI_BASE_URL=LOCAL)

    _call(lib, kind, _answers(lib, json={"own": "service"}), url="http://localhost:8081/v1/chat/completions")

    assert recorder._observations == []
    assert "not recorded" not in capsys.readouterr().out
