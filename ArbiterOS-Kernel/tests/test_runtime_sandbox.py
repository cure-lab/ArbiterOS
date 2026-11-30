"""Initial permissions, hostile requests, lifecycle failure and identity tests."""

import asyncio
import hashlib
import json
import os
import socket
from dataclasses import replace

import pytest

from arbiteros_kernel.runtime.broker import Broker, prepare_model_request, resolve_public
from arbiteros_kernel.runtime.identity import ATTESTATION, attest, bind_runtime_identity
from arbiteros_kernel.runtime.manager import LABEL, SandboxManager, write_json
from arbiteros_kernel.runtime.profile import Profile, SandboxError


@pytest.fixture
def profile(tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (project / "config").mkdir()
    (project / "config/important.json").write_text("keep me")
    return Profile(workspace=str(project.resolve()), model="test;codex", protected_paths=("config/important.json",))


@pytest.fixture
def broker_config():
    return {"instance_id": "sb-" + "a" * 24, "identity_key": "ab" * 32, "model": "test;codex",
            "gateway_url": "http://host.docker.internal:4000", "allowed_hosts": ["example.com"], "allowed_ports": [80, 443]}


def test_protected_file_and_ancestors_are_pinned(profile):
    profile.validate()
    mounts = profile.mounts()
    assert len(mounts) == 3
    assert "dst=/workspace/config," in mounts[1]
    assert "dst=/workspace/config/important.json," in mounts[2] and mounts[2].endswith(",readonly")
    assert all("bind-nonrecursive=true" in mount for mount in mounts)


@pytest.mark.parametrize("change", [
    {"protected_paths": ("../host",)}, {"protected_paths": ("missing",)},
    {"allowed_hosts": ("*.example.com",)}, {"allowed_hosts": ("127.0.0.1",)},
    {"allowed_hosts": ("https://example.com",)}, {"allowed_ports": (22,)},
    {"uid": 0}, {"uid": 1001}, {"memory_mb": True}, {"cpus": float("nan")},
    {"model": "test;openclaw"}, {"workspace_read_only": "false"},
    {"gateway_url": "http://localhost:4000"},
])
def test_reject_invalid_permissions(profile, change):
    with pytest.raises(SandboxError):
        replace(profile, **change).validate()


def test_host_socket_and_hardlink_cannot_enter_workspace(profile, tmp_path, monkeypatch):
    sock = socket.socket(socket.AF_UNIX)
    path = tmp_path / "project" / "host.sock"
    try:
        with monkeypatch.context() as context:
            context.chdir(path.parent)
            sock.bind("host.sock")
        with pytest.raises(SandboxError, match="IPC"):
            profile.validate()
    finally:
        sock.close()
        path.unlink(missing_ok=True)
    external = tmp_path / "outside"
    external.write_text("secret")
    os.link(external, tmp_path / "project/alias")
    with pytest.raises(SandboxError, match="Hard-linked"):
        profile.validate()


def test_protected_symlinks_and_control_files_rejected(profile, tmp_path):
    root = tmp_path / "project"
    (root / "alias").symlink_to("config/important.json")
    with pytest.raises(SandboxError, match="symlink"):
        replace(profile, protected_paths=("alias",)).validate()
    with pytest.raises(SandboxError, match="control"):
        profile.validate(control_roots=(root / "kernel",))


def test_broker_removes_policy_bypass_and_binds_route_and_session(broker_config):
    original = {"model": "hostile;codex;admin", "input": "hello", "prompt_cache_key": "shared", "client_metadata": {"session_id": "shared"},
                "metadata": {"arbiteros_depends_on_sidecar_internal": True, "arbiteros_trace_id": "victim", "arbiteros_sandbox_id": "victim"}}
    data = json.loads(prepare_model_request(json.dumps(original).encode(), "/v1/responses", broker_config))
    assert data["model"] == "test;codex"
    assert "client_metadata" not in data
    assert set(data["metadata"]) == {ATTESTATION}
    assert data["prompt_cache_key"].startswith(broker_config["instance_id"])
    other = {**broker_config, "instance_id": "sb-" + "b" * 24}
    other_data = json.loads(prepare_model_request(json.dumps(original).encode(), "/v1/responses", other))
    assert data["prompt_cache_key"] != other_data["prompt_cache_key"]


@pytest.mark.parametrize("extra", [{"api_base": "https://attacker.example"}, {"extra_body": {}},
                                  {"tools": [{"type": "web_search"}]}, {"tools": [{"type": "mcp"}]}])
def test_broker_rejects_forwarding_overrides_and_server_tools(broker_config, extra):
    with pytest.raises(SandboxError):
        prepare_model_request(json.dumps({"input": "hello", **extra}).encode(), "/v1/responses", broker_config)


def test_local_namespaces_allowed_but_remote_tools_cannot_hide_in_them(broker_config):
    namespace = {"type": "namespace", "name": "functions", "tools": [{"type": "function", "name": "exec_command"}]}
    request = {"input": "hello", "tools": [namespace]}
    assert json.loads(prepare_model_request(json.dumps(request).encode(), "/v1/responses", broker_config))["tools"] == [namespace]
    namespace["tools"].append({"type": "mcp", "server_url": "https://example.com"})
    with pytest.raises(SandboxError):
        prepare_model_request(json.dumps(request).encode(), "/v1/responses", broker_config)
    with pytest.raises(SandboxError):
        prepare_model_request(json.dumps({"input": [{"type": "tool_search_output", "tools": [namespace]}]}).encode(), "/v1/responses", broker_config)


@pytest.mark.parametrize("target,method", [("example.com.attacker.example:443", "CONNECT"), ("127.0.0.1:443", "CONNECT"),
                                           ("example.com:22", "CONNECT"), ("example.com:443/x", "CONNECT"),
                                           ("http://example.com@localhost/", "GET")])
def test_no_suffix_credentials_or_port_bypass(broker_config, target, method):
    with pytest.raises(SandboxError):
        Broker(broker_config).destination(target, method)


@pytest.mark.parametrize("ip", ["127.0.0.1", "169.254.169.254", "10.0.0.1", "::1", "::ffff:127.0.0.1", "224.0.0.1"])
def test_dns_private_answers_denied(monkeypatch, ip):
    async def check():
        loop = asyncio.get_running_loop()
        async def addresses(*args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
                    (socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443))]
        monkeypatch.setattr(loop, "getaddrinfo", addresses)
        with pytest.raises(SandboxError, match="Private"):
            await resolve_public("example.com", 443)
    asyncio.run(check())


def test_signed_identity_rejects_forgery_and_stopped_instance(tmp_path, monkeypatch, broker_config):
    monkeypatch.setenv("ARBITEROS_RUNTIME_DIR", str(tmp_path))
    path = tmp_path / broker_config["instance_id"]
    path.mkdir()
    (path / "identity.key").write_text(broker_config["identity_key"])
    state = {"status": "running", "profile": {"model": "test;codex"}}
    write_json(path / "state.json", state)
    data = {"model": "test;codex", "metadata": {ATTESTATION: attest(broker_config["instance_id"], broker_config["identity_key"])}}
    assert bind_runtime_identity(data) == broker_config["instance_id"]
    assert ATTESTATION not in data["metadata"]
    assert bind_runtime_identity({"metadata": {"arbiteros_sandbox_id": "fake"}}) is None
    for secret, status in [("00" * 32, "running"), (broker_config["identity_key"], "stopped")]:
        write_json(path / "state.json", {**state, "status": status})
        with pytest.raises(SandboxError):
            bind_runtime_identity({"model": "test;codex", "metadata": {ATTESTATION: attest(broker_config["instance_id"], secret)}})


class FailingDocker:
    """Failure after network allocation must clean up, never start the agent."""
    def __init__(self):
        self.calls = []
        self.network = None

    def call(self, *args, **kwargs):
        self.calls.append(args)
        if args[:2] == ("network", "create"):
            self.network = args[-1]
        if args[0] == "create":
            raise SandboxError("simulated create failure")
        return ""

    def inspect(self, kind, name):
        if kind == "image":
            return {"Id": "sha256:test", "Config": {}}
        if kind == "network" and name == self.network:
            return {"Labels": {LABEL: name.removesuffix("-net")}}
        return {}


def test_failed_launch_cleans_only_owned_resources(profile, tmp_path, monkeypatch):
    monkeypatch.setenv("ARBITEROS_RUNTIME_DIR", str(tmp_path / "state"))
    docker = FailingDocker()
    manager = SandboxManager(docker)
    monkeypatch.setattr(manager, "doctor", lambda: {})
    with pytest.raises(SandboxError, match="simulated"):
        manager.create(profile)
    rows = manager.list()
    assert len(rows) == 1 and rows[0]["status"] == "stopped"
    assert any(c[:2] == ("network", "rm") for c in docker.calls)
    assert not any(c[0] == "start" for c in docker.calls)
    assert not (tmp_path / "state" / rows[0]["id"] / "identity.key").exists()


@pytest.mark.parametrize("discovered", [
    {"type": "function", "name": "read_file", "defer_loading": True},
    {"type": "custom", "name": "apply_patch"},
    {"type": "namespace", "name": "functions", "tools": [{"type": "function", "name": "read_file"}]},
])
def test_client_tool_discovery_round_trip(broker_config, discovered):
    request = {
        "tools": [{"type": "tool_search", "execution": "client", "parameters": {"type": "object"}}],
        "input": [{"type": "tool_search_output", "execution": "client", "call_id": "search-1", "tools": [discovered]}],
    }
    forwarded = json.loads(prepare_model_request(json.dumps(request).encode(), "/v1/responses", broker_config))
    assert forwarded["tools"] == request["tools"]
    assert forwarded["input"] == request["input"]


@pytest.mark.parametrize("execution", [None, "server", "invalid"])
def test_hosted_or_unspecified_tool_search_is_not_enabled(broker_config, execution):
    for request in [
        {"tools": [{"type": "tool_search", "execution": execution}]},
        {"input": [{"type": "tool_search_output", "execution": execution, "tools": []}]},
    ]:
        with pytest.raises(SandboxError):
            prepare_model_request(json.dumps(request).encode(), "/v1/responses", broker_config)


@pytest.mark.parametrize("discovered", [
    {"type": "web_search"}, {"type": "mcp", "server_url": "https://example.com"},
    {"type": "tool_search", "execution": "client"},
    {"type": "namespace", "name": "hidden", "tools": [{"type": "mcp"}]},
])
def test_discovery_cannot_introduce_remote_or_recursive_tools(broker_config, discovered):
    request = {"input": [{"type": "tool_search_output", "execution": "client", "tools": [discovered]}]}
    with pytest.raises(SandboxError):
        prepare_model_request(json.dumps(request).encode(), "/v1/responses", broker_config)
