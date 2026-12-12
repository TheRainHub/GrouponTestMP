"""Shared test helpers (not collected: no test_ prefix)."""
from __future__ import annotations

import contextlib
import json
import socket
from pathlib import Path
from typing import Iterator
from unittest import mock

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
FIXTURE = TESTS_DIR / "fixtures" / "sample_merchants.json"


class NetworkAttempt(AssertionError):
    """Raised by the test guard if anything tries to open a socket or resolve a host."""


@contextlib.contextmanager
def no_network() -> Iterator[list]:
    """Patch socket creation, connect and DNS to raise and record every attempt."""
    attempts: list = []
    real = socket.socket

    class _GuardSocket(real):
        def __init__(self, *args, **kwargs):
            attempts.append(("socket", args))
            raise NetworkAttempt("socket.socket() called during an offline test")

    def _guard(*args, **kwargs):
        attempts.append(("call", args))
        raise NetworkAttempt("network call during an offline test")

    with mock.patch.object(socket, "socket", _GuardSocket), \
            mock.patch.object(socket, "create_connection", _guard), \
            mock.patch.object(socket, "getaddrinfo", _guard), \
            mock.patch.object(socket, "gethostbyname", _guard):
        yield attempts


def load_fixture() -> dict:
    return json.loads(FIXTURE.read_text(encoding="utf-8"))
