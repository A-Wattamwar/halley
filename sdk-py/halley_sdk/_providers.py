"""Which requests go to the provider: the base URLs the shim records and replays under.

A request goes to the provider when its URL is under one of these:

- `api.openai.com`, and any host under `openai.azure.com`: by host alone, whatever the scheme,
  port or path.
- `OPENAI_BASE_URL`, which the OpenAI SDK reads, if it is set.
- `AZURE_OPENAI_ENDPOINT`, which its Azure client reads, if it is set: the base is
  `<endpoint>/openai`, the path the client sends under. The endpoint's host may serve other APIs.
- each URL in `HALLEY_PROVIDER_BASE_URLS`, separated by white space. The CLI sets it from
  `shim.base_urls` in `halley.config.json`.

A URL is under a configured base when it has the same scheme, host and port, and its path is
the base's path or below it: `http://localhost:8080/v1` takes in `/v1/chat/completions`, and not
`/v1beta`, `/health` or port 8081. A port left out is the scheme's own.

A base is read as the HTTP library reads the URL it sends to: by httpx's or httpx2's own `URL`
where one is installed, so that a host that is not ASCII, a space or a letter that is not ASCII
in the path, and `..` come out as they do in the request. The variables are read again when
their text changes, so a base the agent sets itself, as `load_dotenv()` does, counts from then on.

Besides, a POST whose URL contains "openai" is taken to be a call to the provider, as before
base URLs could be configured (`guessed`). A base URL given in code, `OpenAI(base_url=...)`,
is in no environment, and pure mode would otherwise send its calls. Only a JSON POST is taken
so; any other request to such a URL is left alone.

Stdlib only, with httpx, httpx2 and `idna` if they are there.
"""

import importlib
import os
import socket
from dataclasses import dataclass
from typing import Any, Callable
from urllib.parse import urlsplit

BASE_URLS_VAR = "HALLEY_PROVIDER_BASE_URLS"
# Read whole, each as one URL, as the SDK reads it.
_SINGLE_VARS = ("OPENAI_BASE_URL", "AZURE_OPENAI_ENDPOINT")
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


def _ascii_host(host: str) -> str | None:
    """`host` as httpx sends it: lower case, without a trailing dot, in IDNA form if it is not
    ASCII. None if it cannot be encoded."""
    host = host.lower().rstrip(".")
    if host.isascii():
        return host
    try:
        import idna  # what httpx and httpx2 encode with
    except ImportError:
        idna = None
    try:
        if idna is not None:
            return idna.encode(host).decode("ascii")
        return host.encode("idna").decode("ascii")
    except (UnicodeError, ValueError):  # idna.IDNAError is a UnicodeError
        return None


def _library_url() -> Callable[[str], Any] | None:
    """The `URL` class of an installed HTTP library the shim patches, or None."""
    for name in ("httpx", "httpx2"):
        try:
            return importlib.import_module(name).URL
        except (ImportError, AttributeError):
            continue
    return None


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
        host = _ascii_host(split.hostname or "")
        port = split.port
    except ValueError:  # a port that is not a number, or out of range
        return None
    if scheme not in _DEFAULT_PORTS or not host:
        return None
    return scheme, host, port or _DEFAULT_PORTS[scheme], split.path


def parse_base(url: str) -> Base | None:
    """A base URL as it is compared, or None if it is not an http or https URL with a host."""
    if not url or url != url.lstrip() or any(ord(c) < 0x20 or ord(c) == 0x7F for c in url):
        return None  # the SDK cannot send to it either
    library_url = _library_url()
    if library_url is not None:
        try:
            url = str(library_url(url))
        except Exception:  # each library's own InvalidURL, or a ValueError
            return None
    parts = _parts(url)
    if parts is None:
        return None
    scheme, host, port, path = parts
    return Base(scheme, host, port, path.rstrip("/"))


def _port_number(port: Any) -> int | None:
    """The number of a port as `getaddrinfo` takes it: a number, digits, or a service name."""
    if isinstance(port, bytes):
        port = port.decode("ascii", "replace")
    if isinstance(port, int):
        return port
    if not isinstance(port, str):
        return None
    try:
        if port.isdecimal() and port.isascii():
            return int(port)
        return socket.getservbyname(port.lower(), "tcp")
    except (OSError, ValueError):  # no such service; a NUL; too many digits for int()
        return None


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
        """Whether a name lookup of `host` for `port` is one for the provider alone.

        OpenAI's and Azure's hosts are matched by name. A configured base is matched by host and
        port, and only if it has no path: a lookup does not say which path it is for, and a base
        under `/v1` shares its host and port with what is beside it, such as `/health`.
        """
        if is_provider_host(host):
            return True
        if isinstance(host, bytes):
            host = host.decode("ascii", "replace")
        if not isinstance(host, str):
            return False
        host = _ascii_host(host)
        port = _port_number(port)
        return any(not base.path and base.host == host and base.port == port for base in self.bases)


def _given(environ: Any) -> tuple[str, ...]:
    """The text of each variable that names a base, in order, as the environment holds it."""
    return tuple(environ.get(name, "") for name in (*_SINGLE_VARS, BASE_URLS_VAR))


def _from(given: tuple[str, ...]) -> Providers:
    openai_base, azure_endpoint, many = given
    urls = [openai_base] if openai_base else []
    if azure_endpoint:
        urls.append(azure_endpoint.rstrip("/") + "/openai")  # as openai's AzureOpenAI builds it
    urls += many.split()
    bases, unreadable = [], []
    for url in urls:
        base = parse_base(url)
        if base is None:
            unreadable.append(url)
        elif base not in bases:
            bases.append(base)
    return Providers(tuple(bases), tuple(unreadable))


def load(environ: Any = None) -> Providers:
    """The providers as the environment names them."""
    return _from(_given(os.environ if environ is None else environ))


class Current:
    """The providers as `os.environ` names them now, read again when the variables change."""

    def __init__(self) -> None:
        self._given: tuple[str, ...] | None = None
        self._providers = Providers((), ())

    def get(self) -> Providers:
        given = _given(os.environ)
        if given != self._given:
            self._given, self._providers = given, _from(given)
            report(self._providers)
        return self._providers


def guessed(method: str, url: Any) -> bool:
    """Whether a request is taken for a call to the provider by its URL alone: a POST whose
    URL contains "openai"."""
    return method == "POST" and "openai" in str(url).lower()


def say(message: str) -> None:
    """Print a line of the shim's, and go on if it cannot be printed: a standard output that is
    closed must not stop the shim from loading, or fail the agent's own call."""
    try:
        print(message, flush=True)
    except Exception:  # a closed stream, one without flush, one whose write raises
        pass


def report(providers: Providers) -> None:
    """Say which configured base URLs could not be read."""
    for url in providers.unreadable:
        say(
            f"[halley-shim] provider base URL {url!a} is not an http or https URL with a host: "
            f"requests to it are not recorded or replayed"
        )
