"""HTTP clients shared by the bridge, HUD and guide services."""

import sys
from typing import Any

import aiohttp


def http_connector(*, keepalive_timeout: float = 15.0) -> aiohttp.TCPConnector:
    # Optional aiodns may require a SelectorEventLoop on Windows. Keep the
    # application's default loop and use the system resolver on that platform.
    resolver = aiohttp.ThreadedResolver() if sys.platform == "win32" else None
    return aiohttp.TCPConnector(resolver=resolver, keepalive_timeout=keepalive_timeout)


def client_session(**kwargs: Any) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(connector=http_connector(), **kwargs)
