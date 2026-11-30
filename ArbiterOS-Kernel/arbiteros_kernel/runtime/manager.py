"""Host-side lifecycle controller. All mutation is scoped to labelled resources."""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .identity import instance_path, record_event, state_root
from .profile import Profile, SandboxError
from .control import LIVE_FIELDS, NETWORK_FIELDS, RESOURCE_FIELDS, validate_network

LABEL = "io.arbiteros.sandbox"
PACKAGE = Path(__file__).resolve().parent


class Docker:
    def call(self, *args: str, check: bool = True, timeout: int = 60) -> str:
        try:
            result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(f"Docker unavailable: {exc}") from exc
        if check and result.returncode:
            raise SandboxError(f"Docker {' '.join(args[:2])} failed: {result.stderr.strip()[:1200]}")
        # Docker forwards the container's stderr to CLI stderr, even on success.
        return (result.stdout + (result.stderr if args and args[0] == "logs" else "")).strip()

    def inspect(self, kind: str, name: str) -> dict:
        try:
            result = subprocess.run(["docker", kind, "inspect", name], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(f"Docker inspect unavailable: {exc}") from exc
        if result.returncode:
            if "No such" in result.stderr or "not found" in result.stderr:
                return {}
            raise SandboxError(f"Docker inspect failed: {result.stderr.strip()[:600]}")
        items = json.loads(result.stdout)
        return items[0] if items else {}

    def attach(self, name: str) -> int:
        flags = ["--interactive"] if sys.stdin.isatty() else []
        return subprocess.call(["docker", "start", "--attach", *flags, name])


def write_json(path: Path, value: dict, mode: int = 0o600):
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "w") as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
        file.flush()
        os.fsync(file.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


@contextmanager
def controller_lock():
    root = state_root()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(root, 0o700)
    with open(root / ".lock", "a") as file:
        fcntl.flock(file, fcntl.LOCK_EX)
        yield


def codex_command(profile: Profile, args: list[str]) -> list[str]:
    return ["codex", "--dangerously-bypass-approvals-and-sandbox", "--model", profile.model,
            "-c", 'model_provider="arbiteros"',
            "-c", 'model_providers.arbiteros.name="ArbiterOS"',
            "-c", 'model_providers.arbiteros.base_url="http://127.0.0.1:8081/v1"',
            "-c", 'model_providers.arbiteros.env_key="ARBITEROS_MODEL_TOKEN"',
            "-c", 'model_providers.arbiteros.wire_api="responses"',
            "-c", 'web_search="disabled"',
            "-c", 'features.image_generation=false',
            "-c", 'features.enable_request_compression=false', *args]


class SandboxManager:
    def __init__(self, docker: Docker | None = None):
        self.docker = docker or Docker()

    def doctor(self) -> dict:
        info = json.loads(self.docker.call("info", "--format", "{{json .}}"))
        if info.get("OSType") != "linux":
            raise SandboxError("A running Linux Docker engine is required")
        if not all(info.get(key) for key in ("MemoryLimit", "CpuCfsQuota", "PidsLimit")):
            raise SandboxError("Docker must support memory, CPU and process limits")
        if any("rootless" in x or "userns" in x for x in info.get("SecurityOptions", [])):
            raise SandboxError("Phase 1 requires the standard Docker UID mapping; rootless/userns-remap are not validated")
        # A remote Docker daemon resolves mount sources on another computer.
        endpoint = os.environ.get("DOCKER_HOST")
        if not endpoint:
            context = json.loads(self.docker.call("context", "inspect"))[0]
            endpoint = context["Endpoints"]["docker"]["Host"]
        if not endpoint.startswith("unix://"):
            raise SandboxError("Phase 1 requires a local Docker Unix socket")
        return {"engine": info.get("ServerVersion"), "os": info["OSType"], "state_dir": str(state_root()), "seccomp": "bundled Moby profile (explicitly applied)"}

    def build(self, codex_version: str = "0.133.0"):
        self.doctor()
        import re
        if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", codex_version):
            raise SandboxError("Codex version must be an exact x.y.z release")
        for kind in ("broker", "agent"):
            args = ["docker", "build", "-t", f"arbiteros-{kind}:step1", "-f", str(PACKAGE / "docker" / f"{kind}.Dockerfile")]
            if kind == "agent":
                args += ["--build-arg", f"CODEX_VERSION={codex_version}"]
            if subprocess.call([*args, str(PACKAGE)]) != 0:
                raise SandboxError(f"{kind} image build failed")

    def _base_options(self, name: str, instance_id: str) -> list[str]:
        return ["--name", name, "--label", f"{LABEL}={instance_id}", "--restart=no", "--read-only", "--cap-drop=ALL",
                "--security-opt=no-new-privileges:true", "--security-opt", f"seccomp={PACKAGE / 'docker' / 'seccomp.json'}",
                "--log-driver=json-file", "--log-opt=max-size=10m", "--log-opt=max-file=2"]

    def _image(self, reference: str) -> str:
        image = self.docker.inspect("image", reference)
        if not image:
            raise SandboxError(f"Image not built: {reference}. Run runtime build first.")
        if image.get("Config", {}).get("Volumes"):
            raise SandboxError("Agent/broker images may not declare anonymous volumes")
        return image["Id"]  # Pin the validated image even if its tag is changed concurrently.

    def create(self, profile: Profile, *, command: list[str] | None = None, tty: bool = False, gateway_key: str = "") -> str:
        self.doctor()
        profile.validate(control_roots=(state_root(), PACKAGE.parents[1]))
        if any(c in gateway_key for c in ("\r", "\n")):
            raise SandboxError("Invalid Gateway API key")
        command = command or codex_command(profile, [])
        if not command or any(not isinstance(x, str) or "\0" in x for x in command):
            raise SandboxError("Command must contain valid arguments")
        agent_image, broker_image = self._image(profile.agent_image), self._image(profile.broker_image)
        with controller_lock():
            # Workspaces may be shared; resources and lifecycle belong to each instance.
            instance_id = "sb-" + secrets.token_hex(12)
            path = instance_path(instance_id)
            path.mkdir(mode=0o700)
            secret = secrets.token_hex(32)
            key_file = path / "identity.key"
            key_file.write_text(secret)
            key_file.chmod(0o600)
            state = {"id": instance_id, "status": "starting", "created_at": time.time(), "profile": profile.to_dict(), "initial_profile": profile.to_dict(),
                     "agent": instance_id + "-agent", "broker": instance_id + "-broker", "network": instance_id + "-net"}
            write_json(path / "state.json", state)
            config = {"instance_id": instance_id, "identity_key": secret, "gateway_url": profile.gateway_url,
                      "gateway_key": gateway_key, "model": profile.model, "allowed_hosts": profile.allowed_hosts,
                      "allowed_ports": profile.allowed_ports}
            # Parent directory is 0700; only the trusted broker receives this file.
            write_json(path / "broker.json", config, mode=0o444)
            control_dir = path / "control"
            control_dir.mkdir(mode=0o755)
            control_dir.chmod(0o755)
            write_json(control_dir / "network.json", validate_network({
                "allowed_hosts": list(profile.allowed_hosts), "allowed_ports": list(profile.allowed_ports)}), mode=0o444)
            record_event(instance_id, "creating", profile=profile.to_dict())
            try:
                self.docker.call("network", "create", "--label", f"{LABEL}={instance_id}", state["network"])
                self.docker.call("create", *self._base_options(state["broker"], instance_id),
                                 "--network", state["network"], "--add-host=host.docker.internal:host-gateway",
                                 "--cap-add=NET_ADMIN", "--cap-add=SETUID", "--cap-add=SETGID", "--cap-add=SETPCAP",
                                 "--memory=256m", "--memory-swap=256m", "--cpus=1", "--pids-limit=64",
                                 "--tmpfs=/tmp:rw,nosuid,nodev,noexec,size=16m",
                                 "--mount", f"type=bind,src={path / 'broker.json'},dst=/run/arbiteros/broker.json,readonly",
                                 "--mount", f"type=bind,src={control_dir},dst=/run/arbiteros/control,readonly",
                                 broker_image)
                self.docker.call("start", state["broker"])
                deadline = time.monotonic() + 40
                while time.monotonic() < deadline:
                    info = self.docker.inspect("container", state["broker"]).get("State", {})
                    if info.get("Health", {}).get("Status") == "healthy":
                        break
                    if info.get("Status") == "exited" or info.get("Health", {}).get("Status") == "unhealthy":
                        raise SandboxError("Network guard failed; agent was not started. Inspect broker audit logs.")
                    time.sleep(0.25)
                else:
                    raise SandboxError("Network guard readiness timed out; agent was not started")
                args = ["create", *self._base_options(state["agent"], instance_id), "--init",
                        "--network", "container:" + state["broker"], "--ipc=private",
                        "--user", f"{profile.uid}:{profile.gid}", "--workdir=/workspace",
                        f"--memory={profile.memory_mb}m", f"--memory-swap={profile.memory_mb}m", f"--cpus={profile.cpus}", f"--pids-limit={profile.pids}",
                        "--ulimit=nofile=1024:1024", "--ulimit=core=0:0",
                        f"--tmpfs=/tmp:rw,nosuid,nodev,size={profile.tmp_mb}m,mode=1777",
                        f"--tmpfs=/home/agent:rw,nosuid,nodev,size={profile.home_mb}m,uid={profile.uid},gid={profile.gid},mode=700"]
                if tty:
                    args += ["--tty", "--interactive"]
                for mount in profile.mounts():
                    args += ["--mount", mount]
                for key, value in {"HOME": "/home/agent", "CODEX_HOME": "/home/agent/.codex", "TERM": "xterm-256color",
                                   "HTTP_PROXY": "http://127.0.0.1:8080", "HTTPS_PROXY": "http://127.0.0.1:8080",
                                   "http_proxy": "http://127.0.0.1:8080", "https_proxy": "http://127.0.0.1:8080",
                                   "ALL_PROXY": "", "all_proxy": "", "FTP_PROXY": "", "ftp_proxy": "",
                                   "NO_PROXY": "localhost,127.0.0.1", "no_proxy": "localhost,127.0.0.1",
                                   "ARBITEROS_MODEL_TOKEN": "runtime-placeholder", "ARBITEROS_SANDBOX_ID": instance_id}.items():
                    args += ["--env", key + "=" + value]
                # tmpfs home starts empty; Codex requires CODEX_HOME to exist.
                self.docker.call(*args, "--entrypoint", "/bin/sh", agent_image, "-ec",
                                 'umask 077; mkdir -p "$CODEX_HOME"; exec "$@"', "arbiteros-agent", *command)
                record_event(instance_id, "initial_restrictions_applied")
            except BaseException:
                # Keep the original failure; never fall back to a host execution path.
                self._stop(state)
                raise
        return instance_id

    def _broker_control(self, state: dict, action: str) -> dict:
        info = self._assert_owned(state, "container", "broker")
        if not info or not info.get("State", {}).get("Running"):
            raise SandboxError("Broker is not running")
        try:
            result = json.loads(self.docker.call("exec", "--user", "1001", state["broker"],
                "python", "-m", "arbiteros_kernel.runtime.control", action, timeout=20))
            if not result.get("ok") or result.get("protocol") != 1:
                raise ValueError("Invalid broker reply")
            result["network"] = validate_network(result["network"])
            return result
        except (SandboxError, ValueError, KeyError, TypeError) as exc:
            raise SandboxError("Live network control unavailable for this sandbox. "
                               "Older broker images do not support it; the agent was not restarted. "
                               f"Details: {exc}") from exc

    @staticmethod
    def _resource_config(info: dict) -> dict:
        cfg = info["HostConfig"]
        nano = cfg.get("NanoCpus", 0)
        cpus = nano / 1_000_000_000 if nano else cfg.get("CpuQuota", 0) / (cfg.get("CpuPeriod") or 100000)
        return {"memory_mb": cfg.get("Memory", 0) // (1024 * 1024),
                "cpus": cpus, "pids": cfg.get("PidsLimit", 0)}

    def configuration(self, instance_id: str) -> dict:
        with controller_lock():
            return self._configuration(self.load(instance_id))

    def _configuration(self, state: dict) -> dict:
        profile = dict(state["profile"])
        result = {"id": state["id"], "status": state["status"], "profile": profile,
                  "initial_profile": state.get("initial_profile", state["profile"]),
                  "live_editable": [], "requires_new_sandbox": sorted(set(Profile.__dataclass_fields__) - LIVE_FIELDS),
                  "verification": {"resources": "not_running", "network": "not_running"}}
        info = self._assert_owned(state, "container", "agent")
        if not info or not info.get("State", {}).get("Running"):
            result["note"] = "No running agent; profile is the last saved configuration."
            return result
        profile.update(self._resource_config(info))
        result["verification"]["resources"] = "docker_inspect"
        result["live_editable"] = sorted(RESOURCE_FIELDS)
        result["mounts"] = [{"path": m["Destination"], "source": m.get("Source"), "read_only": not m["RW"]}
                            for m in info.get("Mounts", []) if m["Destination"] == "/workspace" or m["Destination"].startswith("/workspace/")]
        for mount in result["mounts"]:
            if mount["path"] == "/workspace":
                profile["workspace_read_only"] = mount["read_only"]
        try:
            live = self._broker_control(state, "get")
            profile.update(live["network"])
            result["verification"]["network"] = "broker_live"
            result["live_editable"] = sorted(LIVE_FIELDS)
            result["network_revision"] = live["revision"]
        except SandboxError as exc:
            result["verification"]["network"] = "unverified_saved_config"
            result["network_note"] = str(exc)
        return result

    def _update_resources(self, state: dict, values: dict):
        args = ["update"]
        if "memory_mb" in values:
            args += ["--memory", str(values["memory_mb"]) + "m", "--memory-swap", str(values["memory_mb"]) + "m"]
        if "cpus" in values:
            args += ["--cpus", str(values["cpus"])]
        if "pids" in values:
            args += ["--pids-limit", str(values["pids"])]
        self.docker.call(*args, state["agent"])

    def update_config(self, instance_id: str, patch: dict) -> dict:
        if not isinstance(patch, dict) or not patch:
            raise SandboxError("Provide at least one field=value")
        unknown = patch.keys() - Profile.__dataclass_fields__.keys()
        if unknown:
            raise SandboxError(f"Unknown profile fields: {sorted(unknown)}")
        with controller_lock():
            state = self.load(instance_id)
            agent = self._assert_owned(state, "container", "agent")
            if state["status"] != "running" or not agent or not agent.get("State", {}).get("Running"):
                raise SandboxError("Live changes require a running sandbox")
            # Validate the entire request before applying any fields.
            forbidden = {k for k, v in patch.items() if k not in LIVE_FIELDS and v != state["profile"].get(k)}
            if forbidden:
                raise SandboxError(f"Cannot change {sorted(forbidden)} without replacing the current sandbox. "
                                   "Nothing changed; the agent was not restarted.")
            patch = {k: v for k, v in patch.items() if k in LIVE_FIELDS}
            current = dict(state["profile"])
            current.update(self._resource_config(agent))
            network_before = None
            if patch.keys() & NETWORK_FIELDS:
                network_before = self._broker_control(state, "get")["network"]
                current.update(network_before)
            candidate = {**current, **patch}
            for key in NETWORK_FIELDS | {"protected_paths"}:
                if not isinstance(candidate[key], (list, tuple)):
                    raise SandboxError(f"{key} must be an array")
            network = validate_network({k: candidate[k] for k in NETWORK_FIELDS})
            candidate.update(network)
            # Workspace contents may legitimately have changed since launch;
            # live config does not remount or re-authorize those paths.
            profile = Profile(**candidate)
            profile.validate(scan_workspace=False)
            changed = {k: candidate[k] for k in patch if candidate[k] != current[k]}
            if not changed:
                return self._configuration(state)
            state.setdefault("initial_profile", dict(state["profile"]))
            before = dict(current)
            network_path = instance_path(instance_id) / "control" / "network.json"
            try:
                resources = {k: v for k, v in changed.items() if k in RESOURCE_FIELDS}
                if resources:
                    self._update_resources(state, resources)
                    observed = self._resource_config(self._assert_owned(state, "container", "agent"))
                    current.update(observed)
                    if any(observed[k] != v for k, v in resources.items()):
                        raise SandboxError("Docker did not apply all requested resource limits")
                if changed.keys() & NETWORK_FIELDS:
                    # Directory bind mount makes atomic host replacements visible.
                    write_json(network_path, network, mode=0o444)
                    live = self._broker_control(state, "reload")
                    current.update(live["network"])
                    if live["network"] != network:
                        raise SandboxError("Broker did not apply the requested network rules")
            except Exception as exc:
                # Docker updates can partially apply. Read back actual values;
                # never report all-or-nothing success on a partial failure.
                try:
                    current.update(self._resource_config(self._assert_owned(state, "container", "agent")))
                except Exception:
                    pass
                if network_before is not None:
                    try:
                        current.update(self._broker_control(state, "get")["network"])
                        write_json(network_path, {k: current[k] for k in NETWORK_FIELDS}, mode=0o444)
                    except Exception:
                        state["config_update_unverified"] = True
                state["profile"] = current
                write_json(instance_path(instance_id) / "state.json", state)
                record_event(instance_id, "config_update_failed", requested=changed, before=before,
                             observed=current, error=str(exc))
                raise SandboxError(f"Config update failed; some changes may have applied. Use sb config {instance_id} to inspect. {exc}") from exc
            state["profile"] = current
            state.pop("config_update_unverified", None)
            state["config_updated_at"] = time.time()
            write_json(instance_path(instance_id) / "state.json", state)
            record_event(instance_id, "config_updated", changes=changed, before=before, after=current)
            return self._configuration(state)

    def load(self, instance_id: str) -> dict:
        return json.loads((instance_path(instance_id) / "state.json").read_text())

    def list(self) -> list[dict]:
        rows = []
        for path in sorted(state_root().glob("sb-*/state.json")):
            rows.append(json.loads(path.read_text()))
        return rows

    def start(self, instance_id: str, *, detach: bool = False) -> int:
        with controller_lock():
            state = self.load(instance_id)
            if state["status"] != "starting":
                raise SandboxError("Sandbox has already started or stopped")
            if not self._assert_owned(state, "container", "agent"):
                raise SandboxError("Agent container is missing")
            broker = self._assert_owned(state, "container", "broker")
            if broker.get("State", {}).get("Health", {}).get("Status") != "healthy":
                raise SandboxError("Network guard is not healthy")
            state["status"] = "running"
            write_json(instance_path(instance_id) / "state.json", state)
            record_event(instance_id, "started")
            if detach:
                self.docker.call("start", state["agent"])
                return 0
        try:
            return self.docker.attach(state["agent"])
        finally:
            self.stop(instance_id)

    def _assert_owned(self, state: dict, kind: str, key: str) -> dict:
        info = self.docker.inspect(kind, state[key])
        labels = info.get("Config", {}).get("Labels", {}) if kind == "container" else info.get("Labels", {})
        if info and labels.get(LABEL) != state["id"]:
            raise SandboxError("Refusing to operate on a resource not owned by this sandbox")
        return info

    def _stop(self, state: dict):
        path = instance_path(state["id"])
        failures = []
        for key in ("agent", "broker"):
            try:
                if self._assert_owned(state, "container", key):
                    if key == "broker":
                        logs = self.docker.call("logs", state[key], check=False)
                        (path / "network.jsonl").write_text(logs)
                    self.docker.call("rm", "--force", state[key])
            except SandboxError as exc:
                failures.append(str(exc))
        try:
            if self._assert_owned(state, "network", "network"):
                self.docker.call("network", "rm", state["network"])
        except SandboxError as exc:
            failures.append(str(exc))
        state["status"] = "cleanup_failed" if failures else "stopped"
        write_json(path / "state.json", state)
        record_event(state["id"], state["status"], errors=failures)
        if not failures:
            (path / "identity.key").unlink(missing_ok=True)
            (path / "broker.json").unlink(missing_ok=True)
        return failures

    def stop(self, instance_id: str):
        with controller_lock():
            failures = self._stop(self.load(instance_id))
        if failures:
            raise SandboxError("Cleanup incomplete; retry stop: " + "; ".join(failures))

    def status(self, instance_id: str) -> dict:
        state = self.load(instance_id)
        for key in ("agent", "broker"):
            info = self._assert_owned(state, "container", key)
            state[key + "_state"] = info.get("State", {}).get("Status", "absent")
        return state
