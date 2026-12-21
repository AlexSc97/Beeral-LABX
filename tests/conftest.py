import socket
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """Cualquier intento de red real hace fallar el test."""
    def _blocked(*a, **k):
        raise RuntimeError("RED BLOQUEADA en tests: no se permiten conexiones reales")
    monkeypatch.setattr(socket.socket, "connect", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)
