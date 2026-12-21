"""Bounded sandbox broker transport; independent of the broker server."""

import json
import socket
from typing import Any


# A distinct operation fails closed on older brokers; a flag on the
# existing "exec" operation could be ignored and allow an image pull.
EXEC_PREINSTALLED = "exec-preinstalled"
MAX_MESSAGE = 131072
MAX_OUTPUT = 262144
SOCKET_ENV = "KITT_SANDBOX_BROKER_SOCKET"
PROFILES = frozenset({"read-only", "workspace-write", "workspace-write+network"})


def send(socket_path: str, payload: dict[str, Any], timeout: float = 5) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout)
        sock.connect(socket_path)
        sock.sendall(json.dumps(payload).encode("utf-8") + b"\n")
        data = bytearray()
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk or len(data) + len(chunk) > 2 * MAX_OUTPUT + 8192:
                raise ConnectionError("broker response incomplete or too large")
            data.extend(chunk)
    reply = json.loads(data)
    if not isinstance(reply, dict):
        raise ValueError("invalid broker reply")
    return reply
