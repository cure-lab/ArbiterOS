"""Trusted broker identity, shared by the broker and Gateway callback."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import time
import uuid
from pathlib import Path

from .profile import SandboxError

ATTESTATION = "arbiteros_runtime_attestation"


def state_root() -> Path:
    override = os.environ.get("ARBITEROS_RUNTIME_DIR")
    return Path(override).expanduser().resolve() if override else Path(__file__).resolve().parents[2] / "log" / "runtime"


def instance_path(instance_id: str) -> Path:
    if not re.fullmatch(r"sb-[a-f0-9]{24}", instance_id):
        raise SandboxError("Invalid sandbox instance ID")
    return state_root() / instance_id


def attest(instance_id: str, secret: str) -> str:
    value = {"id": instance_id, "ts": int(time.time()), "nonce": uuid.uuid4().hex}
    message = f'{value["id"]}:{value["ts"]}:{value["nonce"]}'
    value["sig"] = hmac.new(bytes.fromhex(secret), message.encode(), hashlib.sha256).hexdigest()
    return json.dumps(value, separators=(",", ":"))


def bind_runtime_identity(data: dict) -> str | None:
    metadata = data.get("metadata")
    if not isinstance(metadata, dict):
        return None
    metadata.pop("arbiteros_sandbox_id", None)  # Never trust an agent's self-report.
    assertion = metadata.pop(ATTESTATION, None)
    if assertion is None:
        return None
    try:
        value = json.loads(assertion)
        if type(value["ts"]) is not int or abs(time.time() - value["ts"]) > 120:
            raise ValueError("Expired broker assertion")
        path = instance_path(value["id"])
        state = json.loads((path / "state.json").read_text())
        if state["status"] not in {"starting", "running"}:
            raise ValueError("Sandbox is not running")
        secret = (path / "identity.key").read_text().strip()
        message = f'{value["id"]}:{value["ts"]}:{value["nonce"]}'
        expected = hmac.new(bytes.fromhex(secret), message.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, value["sig"]):
            raise ValueError("Invalid broker assertion")
        if data.get("model") != state["profile"]["model"]:
            raise ValueError("Sandbox model route mismatch")
    except (KeyError, TypeError, ValueError, OSError) as exc:
        raise SandboxError("Untrusted sandbox request") from exc
    metadata["arbiteros_sandbox_id"] = value["id"]
    return value["id"]


def record_event(instance_id: str, kind: str, **fields) -> None:
    record = {"ts": time.time(), "sandbox_id": instance_id, "kind": kind, **fields}
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    # One O_APPEND write; events contain no prompts, authorization headers or keys.
    fd = os.open(instance_path(instance_id) / "events.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line.encode())
    finally:
        os.close(fd)


def record_trace(instance_id: str, trace_id: str) -> None:
    record_event(instance_id, "model_request", trace_id=trace_id)
    from arbiteros_kernel.tui_bridge import emit_event

    emit_event(trace_id=trace_id, level="info", message=f"Sandbox {instance_id}: initial restrictions active", extra={"sandbox_id": instance_id})
