"""Which requests go to the provider: the base URLs the shim records and replays under.

A request goes to the provider when its URL is under one of these:

- `api.openai.com`, and any host under `openai.azure.com`: by host alone, whatever the scheme,
  port or path.
- `OPENAI_BASE_URL`, which the OpenAI SDK reads, if it is set.
- each URL in `HALLEY_PROVIDER_BASE_URLS`, separated by white space. The CLI sets it from
  `shim.base_urls` in `halley.config.json`.

A URL is under a configured base when it has the same scheme, host and port, and its path is
the base's path or below it: `http://localhost:8080/v1` takes in `/v1/chat/completions`, and not
`/v1beta`, `/health` or port 8081. A port left out is the scheme's own.

Besides, a POST whose URL contains "openai" is taken to be a call to the provider, as before
base URLs could be configured (`guessed`). A base URL given in code, `OpenAI(base_url=...)`,
is in no environment, and pure mode would otherwise send its calls. Only a JSON POST is taken
so; any other request to such a URL is left alone.

Stdlib only.
"""

import os
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

BASE_URLS_VAR = "HALLEY_PROVIDER_BASE_URLS"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def is_provider_host(host: Any) -> bool:
    """True for the hosts that serve OpenAI's own API, and Azure's.

    Other hosts carry "openai" in their name without being the API, such as the one tiktoken
    downloads its encodings from.
    """
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if not isinstance(host, str):
        return False
    host = host.lower().rstrip(".")
    return host == "api.openai.com" or host.endswith(".openai.azure.com")


@dataclass(frozen=True)
class Base:
    """A configured base URL, as it is compared."""

    scheme: str
    host: str
    port: int
    path: str  # without a trailing slash; "" for the whole host

    def takes(self, scheme: str, host: str, port: int, path: str) -> bool:
        if (scheme, host, port) != (self.scheme, self.host, self.port):
            return False
        return not self.path or path == self.path or path.startswith(self.path + "/")


def _parts(url: str) -> tuple[str, str, int, str] | None:
    """`(scheme, host, port, path)` of an http or https URL, or None."""
    try:
        split = urlsplit(url)
        scheme = split.scheme.lower()
        host = (split.hostname or "").rstrip(".")
        port = split.port
    except ValueError:  # a port that is not a number, or out of range
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port or _DEFAULT_PORTS[scheme], split.path


def parse_base(url: str) -> Base | None:
    """A base URL as it is compared, or None if it is not an http or https URL with a host."""
    parts = _parts(url.strip())
    if parts is None:
        return None
    scheme, host, port, path = parts
    return Base(scheme, host, port, path.rstrip("/"))


@dataclass(frozen=True)
class Providers:
    """The base URLs in force, and the configured ones that could not be read."""

    bases: tuple[Base, ...]
    unreadable: tuple[str, ...]

    def takes(self, url: Any) -> bool:
        """Whether a request to `url` goes to the provider."""
        parts = _parts(str(url))
        if parts is None:
            return False
        if is_provider_host(parts[1]):
            return True
        return any(base.takes(*parts) for base in self.bases)

    def resolves(self, host: Any, port: Any) -> bool:
        """Whether a name lookup of `host` for `port` is one for the provider.

        OpenAI's and Azure's hosts are matched by name alone. A configured base is matched by
        host and port: a base on `localhost:8080` must not refuse every lookup of localhost.
        """
        if is_provider_host(host):
            return True
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if not isinstance(host, str):
            return False
        host = host.lower().rstrip(".")
        if isinstance(port, bytes):
            port = port.decode("ascii", "replace")
        if isinstance(port, str):
            port = _DEFAULT_PORTS.get(port.lower(), int(port) if port.isdigit() else None)
        return any(base.host == host and base.port == port for base in self.bases)

    def describe(self) -> str:
        names = ["api.openai.com", "*.openai.azure.com"]
        names += [f"{b.scheme}://{b.host}:{b.port}{b.path or '/'}" for b in self.bases]
        return ", ".join(names)


def load(environ: Any = None) -> Providers:
    """The providers as the environment names them."""
    environ = os.environ if environ is None else environ
    given = []
    if environ.get("OPENAI_BASE_URL", "").strip():
        given.append(environ["OPENAI_BASE_URL"].strip())
    given += environ.get(BASE_URLS_VAR, "").split()
    bases, unreadable = [], []
    for url in given:
        base = parse_base(url)
        if base is None:
            unreadable.append(url)
        elif base not in bases:
            bases.append(base)
    return Providers(tuple(bases), tuple(unreadable))


def guessed(method: str, url: Any) -> bool:
    """Whether a request is taken for a call to the provider by its URL alone: a POST whose
    URL contains "openai"."""
    return method == "POST" and "openai" in str(url).lower()


def report(providers: Providers) -> None:
    """Say, once, which configured base URLs could not be read."""
    for url in providers.unreadable:
        print(
            f"[halley-shim] provider base URL {url!r} is not an http or https URL with a host: "
            f"requests to it are not recorded or replayed",
            flush=True,
        )
