"""Broker-private control channel. Never exposed to the agent's TCP namespace."""
from __future__ import annotations

import json
import socket
import sys
from pathlib import Path

from .profile import SandboxError, domain_name

SOCKET_PATH = "/tmp/arbiteros-control.sock"
CONFIG_PATH = Path("/run/arbiteros/control/network.json")
NETWORK_FIELDS = frozenset({"allowed_hosts", "allowed_ports"})
RESOURCE_FIELDS = frozenset({"cpus", "memory_mb", "pids"})
LIVE_FIELDS = NETWORK_FIELDS | RESOURCE_FIELDS


def validate_network(value: dict) -> dict:
    if not isinstance(value, dict) or set(value) != NETWORK_FIELDS:
        raise SandboxError("Network config requires allowed_hosts and allowed_ports")
    hosts, ports = value["allowed_hosts"], value["allowed_ports"]
    if not isinstance(hosts, list) or not isinstance(ports, list):
        raise SandboxError("allowed_hosts and allowed_ports must be JSON arrays")
    if len(hosts) > 512 or len(ports) > 2:
        raise SandboxError("Network config is too large")
    hosts = sorted({domain_name(host) for host in hosts})
    if any(type(port) is not int or port not in {80, 443} for port in ports):
        raise SandboxError("Only HTTP 80 and HTTPS 443 ports are supported")
    return {"allowed_hosts": hosts, "allowed_ports": sorted(set(ports))}


def request(action: str) -> dict:
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(15)
        client.connect(SOCKET_PATH)
        client.sendall(json.dumps({"action": action}).encode() + b"\n")
        with client.makefile("rb") as reader:
            result = json.loads(reader.readline(65536))
    if not result.get("ok"):
        raise SandboxError(result.get("error", "Broker control failed"))
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(request(sys.argv[1])))
    except (OSError, ValueError, SandboxError, IndexError) as exc:
        print(f"Broker control unavailable: {exc}", file=sys.stderr)
        sys.exit(1)
