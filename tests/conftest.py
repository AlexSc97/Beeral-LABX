import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Cualquier intento de red real hace fallar el test (salvo loopback interno del event loop)."""
    real_connect = socket.socket.connect
    real_getaddrinfo = socket.getaddrinfo
    loopback = {"127.0.0.1", "localhost", "::1"}

    def _blocked_connect(self, address, *a, **k):
        host = address[0] if isinstance(address, tuple) and address else address
        if isinstance(host, str) and host in loopback:
            return real_connect(self, address, *a, **k)
        raise RuntimeError("RED BLOQUEADA en tests: no se permiten conexiones reales")

    def _blocked_getaddrinfo(host, *a, **k):
        if isinstance(host, str) and host in loopback:
            return real_getaddrinfo(host, *a, **k)
        raise RuntimeError("RED BLOQUEADA en tests: no se permiten conexiones reales")

    monkeypatch.setattr(socket.socket, "connect", _blocked_connect)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked_getaddrinfo)
