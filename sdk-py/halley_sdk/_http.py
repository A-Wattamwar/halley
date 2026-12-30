"""The HTTP client libraries the shim patches.

openai 1.x and 2.x send through httpx; openai 3.76 sends through httpx2. The two libraries
share the send, Request and Response shapes the shim relies on, so one pair of replacements
serves both: one for the synchronous client and one for the async client.
"""

import importlib
import json
import sys
from typing import Any, Callable

LIBRARIES = ("httpx", "httpx2")
SYNC = "Client"
ASYNC = "AsyncClient"

# Original send methods, keyed by (library name, client class name).
Originals = dict[tuple[str, str], Callable]


def library_of(obj: Any) -> str:
    """Name of the library a request or response object comes from.

    Walks the class hierarchy, so a subclass defined elsewhere resolves to its base.
    """
    for cls in type(obj).__mro__:
        name = cls.__module__.partition(".")[0]
        if name in LIBRARIES:
            return name
    raise TypeError(f"{type(obj).__name__} is not a request or response of {', '.join(LIBRARIES)}")


def response_class(request: Any) -> type:
    """The Response class of the library a request comes from."""
    return sys.modules[library_of(request)].Response


def _stream_errors() -> tuple[type, ...]:
    """The error each loaded library raises for a body that has not been read."""
    return tuple(sys.modules[name].StreamError for name in LIBRARIES if name in sys.modules)


def read_json(obj: Any, attribute: str) -> Any | None:
    """Parse `request.content` or `response.text` as JSON.

    Returns None when the body is empty, is not JSON, or has not been read: a multipart
    upload or a streamed response cannot be read here without consuming it.
    """
    try:
        raw = getattr(obj, attribute)
        return json.loads(raw) if raw else None
    except (json.JSONDecodeError, UnicodeDecodeError, *_stream_errors()):
        return None


def patch_send(sync_send: Callable, async_send: Callable) -> Originals:
    """Replace Client.send and AsyncClient.send in every library that can be imported.

    Returns the original methods; an empty dict when no library is installed.
    """
    originals: Originals = {}
    for name in LIBRARIES:
        try:
            module = importlib.import_module(name)
        except ImportError:
            continue
        for client, replacement in ((SYNC, sync_send), (ASYNC, async_send)):
            originals[(name, client)] = getattr(module, client).send
            getattr(module, client).send = replacement
    return originals


def restore_send(originals: Originals) -> None:
    """Put back the methods patch_send replaced."""
    for (name, client), original in originals.items():
        getattr(sys.modules[name], client).send = original


def patched_names(originals: Originals) -> str:
    """The patched classes as text, for messages."""
    return ", ".join(f"{name}.{client}" for name, client in originals) or "none"
