"""Validated, host-owned initial permissions. No arbitrary Docker options."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import stat
from dataclasses import asdict, dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit


class SandboxError(RuntimeError):
    pass


def domain_name(value: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise SandboxError("Network targets must be exact host names (no URLs or wildcards)")
    value = value.rstrip(".").encode("idna").decode("ascii").lower()
    if len(value) > 253 or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", x) for x in value.split(".")):
        raise SandboxError(f"Invalid host name: {value!r}")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        return value
    raise SandboxError("Use exact DNS names, not IP literals, in allowed_hosts")


def overlaps(a: Path, b: Path) -> bool:
    return a == b or a in b.parents or b in a.parents


@dataclass(frozen=True)
class Profile:
    workspace: str
    model: str
    protected_paths: tuple[str, ...] = ()
    allowed_hosts: tuple[str, ...] = ()
    allowed_ports: tuple[int, ...] = (443,)
    workspace_read_only: bool = False
    gateway_url: str = "http://host.docker.internal:4000"
    agent_image: str = "arbiteros-agent:step1"
    broker_image: str = "arbiteros-broker:step1"
    memory_mb: int = 2048
    cpus: float = 2.0
    pids: int = 256
    tmp_mb: int = 256
    home_mb: int = 256
    uid: int = os.getuid() if os.getuid() not in {0, 1001} else 1000
    gid: int = os.getgid() if os.getgid() not in {0, 1001} else 1000

    @classmethod
    def load(cls, filename: str | Path) -> "Profile":
        path = Path(filename).expanduser().resolve(strict=True)
        raw = json.loads(path.read_text())
        if not isinstance(raw, dict):
            raise SandboxError("Profile must be a JSON object")
        unknown = raw.keys() - cls.__dataclass_fields__.keys()
        if unknown:
            raise SandboxError(f"Unknown profile fields: {sorted(unknown)}")
        for name in ("protected_paths", "allowed_hosts", "allowed_ports"):
            if name in raw:
                if not isinstance(raw[name], list):
                    raise SandboxError(f"{name} must be a list")
                raw[name] = tuple(raw[name])
        if isinstance(raw.get("workspace"), str):
            p = Path(raw["workspace"]).expanduser()
            raw["workspace"] = str((path.parent / p).resolve(strict=True))
        try:
            return cls(**raw)
        except TypeError as exc:
            raise SandboxError(str(exc)) from exc

    def validate(self, *, control_roots: tuple[Path, ...] = (), scan_workspace: bool = True) -> None:
        if not isinstance(self.workspace, str):
            raise SandboxError("workspace must be a directory path")
        workspace = Path(self.workspace)
        if not workspace.is_absolute() or not workspace.is_dir() or workspace.resolve() != workspace:
            raise SandboxError("workspace must be an existing, canonical absolute directory")
        if any(c in self.workspace for c in (",", "\n", "\r")):
            raise SandboxError("Workspace path contains unsupported mount-option characters")
        if workspace == Path(workspace.anchor) or workspace == Path.home():
            raise SandboxError("Select a project directory, not the host root or home")
        for root in control_roots:
            if overlaps(workspace, root.resolve()):
                raise SandboxError(f"Workspace overlaps trusted ArbiterOS control files: {root}")
        if type(self.workspace_read_only) is not bool:
            raise SandboxError("workspace_read_only must be boolean")
        if not isinstance(self.model, str) or not re.fullmatch(r"[^;\s]+;codex(?:;[^;\s]+)?", self.model):
            raise SandboxError("Phase 1 requires model 'route_model;codex[;role]'")
        for field, low, high in (("memory_mb", 128, 131072), ("pids", 16, 4096),
                                 ("tmp_mb", 16, 8192), ("home_mb", 16, 8192),
                                 ("uid", 1, 65534), ("gid", 1, 65534)):
            value = getattr(self, field)
            if type(value) is not int or not low <= value <= high:
                raise SandboxError(f"{field} must be an integer in [{low}, {high}]")
        if self.uid == 1001 or self.gid == 1001:
            raise SandboxError("UID/GID 1001 is reserved for the trusted network broker")
        if type(self.cpus) not in (int, float) or not math.isfinite(self.cpus) or not 0.1 <= self.cpus <= 128:
            raise SandboxError("cpus must be in [0.1, 128]")
        for image in (self.agent_image, self.broker_image):
            if not isinstance(image, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._/@:-]*", image):
                raise SandboxError("Invalid container image reference")
        url = urlsplit(self.gateway_url)
        if url.scheme not in {"http", "https"} or not url.hostname or url.username or url.password or url.path not in {"", "/"} or url.query or url.fragment:
            raise SandboxError("gateway_url must be an HTTP(S) origin without path or credentials")
        if url.hostname in {"localhost", "127.0.0.1", "::1"}:
            raise SandboxError("Gateway is outside the container: use host.docker.internal")
        _ = url.port  # Reject malformed ports now, before creating resources.
        for host in self.allowed_hosts:
            domain_name(host)
        if any(type(port) is not int or port not in {80, 443} for port in self.allowed_ports):
            raise SandboxError("Phase 1 supports outbound HTTP/HTTPS ports 80 and 443 only")
        if not scan_workspace:
            return
        for relative in self.protected_paths:
            if not isinstance(relative, str):
                raise SandboxError("protected_paths must contain relative paths")
            p = PurePosixPath(relative)
            if p.is_absolute() or not p.parts or any(x in {"..", "."} for x in p.parts) or str(p) != relative or any(c in relative for c in (",", "\n", "\r")):
                raise SandboxError(f"Invalid protected path: {relative!r}")
            full = workspace / relative
            if not full.exists() or full.resolve() != full or not (full.is_file() or full.is_dir()):
                raise SandboxError(f"Protected path must exist and have no symlink components: {relative}")
        # AF_UNIX sockets and device nodes can provide host access without TCP/IP.
        # Hard links can expose writable aliases outside the authorized directory.
        for base, dirs, names in os.walk(workspace, followlinks=False, onerror=lambda e: (_ for _ in ()).throw(e)):
            for name in dirs + names:
                p = Path(base) / name
                s = p.lstat()
                if stat.S_ISLNK(s.st_mode):
                    continue  # Resolved in the container, never a host mount source.
                if not (stat.S_ISDIR(s.st_mode) or stat.S_ISREG(s.st_mode)):
                    raise SandboxError(f"Host IPC/device/special file in workspace: {p}")
                if stat.S_ISREG(s.st_mode) and s.st_nlink > 1:
                    raise SandboxError(f"Hard-linked host file in workspace: {p}")
                if p.is_mount():
                    raise SandboxError(f"Nested host mount in workspace: {p}")

    def to_dict(self) -> dict:
        return asdict(self)

    def mounts(self) -> list[str]:
        """Pin protected ancestors as mountpoints too: they cannot be renamed."""
        modes = {"": self.workspace_read_only}
        for name in self.protected_paths:
            p = PurePosixPath(name)
            for parent in reversed(p.parents):
                if str(parent) != ".":
                    modes.setdefault(str(parent), False)
            modes[name] = True
        result = []
        for relative in sorted(modes, key=lambda p: (len(PurePosixPath(p).parts), p)):
            source = Path(self.workspace) / relative
            target = str(PurePosixPath("/workspace") / relative)
            readonly = modes[relative] or self.workspace_read_only or any(
                PurePosixPath(p) in PurePosixPath(relative).parents for p in self.protected_paths
            )
            options = f"type=bind,src={source},dst={target},bind-propagation=rprivate,bind-nonrecursive=true"
            result.append(options + (",readonly" if readonly else ""))
        return result
