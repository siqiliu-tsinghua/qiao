"""Test-wide fixtures.

Nothing here is about qiao's behaviour; it is about keeping the developer's
environment from leaking into the runs.
"""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def isolate_from_ambient_proxies(monkeypatch: pytest.MonkeyPatch) -> None:
    """Hide `*_proxy` variables from every test.

    httpx reads them whenever `trust_env` is on, and it builds the proxy
    transport eagerly — so `ALL_PROXY=socks5://…` fails the connection to a
    loopback test server with `the 'socksio' package is not installed`, even
    though `NO_PROXY` covers 127.0.0.1. The failure names a missing package and
    points nowhere near the cause.

    This matters more here than in most projects: qiao exists for people behind
    the Great Firewall, so its developers have these variables set by default.
    The tests never talk to anything but loopback, so there is nothing a proxy
    could legitimately do for them.
    """
    for name in list(os.environ):
        if name.lower().endswith("_proxy"):
            monkeypatch.delenv(name, raising=False)
