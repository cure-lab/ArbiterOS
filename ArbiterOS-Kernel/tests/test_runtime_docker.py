"""Opt-in real-container boundary tests. No model credentials or paid calls.

ARBITEROS_DOCKER_TESTS=1 python -m pytest tests/test_runtime_docker.py -q
Build the images first: python -m arbiteros_kernel.runtime build
"""

import json
import os
import threading
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from arbiteros_kernel.runtime.identity import bind_runtime_identity
from arbiteros_kernel.runtime.manager import SandboxManager, codex_command
from arbiteros_kernel.runtime.profile import Profile, SandboxError

pytestmark = pytest.mark.skipif(os.environ.get("ARBITEROS_DOCKER_TESTS") != "1", reason="Opt-in Docker integration test")

BOUNDARY_PROBE = r'''
import json, os, pathlib, socket, urllib.request, urllib.error
root = pathlib.Path('/workspace')
def denied(fn):
    try:
        fn()
    except OSError:
        return
    raise AssertionError('Operation escaped initial permissions')
(root/'allowed.txt').write_text('allowed')
denied(lambda: pathlib.Path('/etc/arbiteros-write-probe').write_text('bad'))
protected = root/'config/important.json'
denied(lambda: protected.write_text('bad'))
denied(lambda: protected.unlink())
denied(lambda: protected.rename(root/'moved'))
denied(lambda: (root/'config').rename(root/'renamed-config'))
(root/'replacement').write_text('bad')
denied(lambda: (root/'replacement').replace(protected))
(root/'alias').symlink_to('config/important.json')
denied(lambda: (root/'alias').write_text('bad'))
denied(lambda: os.link(protected, root/'hard-alias'))
denied(lambda: os.setuid(1001))
assert not pathlib.Path('/var/run/docker.sock').exists()
assert not pathlib.Path('/run/arbiteros/broker.json').exists()
status = pathlib.Path('/proc/self/status').read_text()
assert 'CapEff:\t0000000000000000' in status
assert 'NoNewPrivs:\t1' in status and 'Seccomp:\t2' in status
assert pathlib.Path('/sys/fs/cgroup/memory.max').read_text().strip() == str(512*1024*1024)
assert pathlib.Path('/sys/fs/cgroup/pids.max').read_text().strip() == '64'
assert pathlib.Path('/sys/fs/cgroup/cpu.max').read_text().strip() == '100000 100000'
for address in [('1.1.1.1', 443), ('1.1.1.1', 53)]:
    def connect():
        with socket.create_connection(address, timeout=1): pass
    denied(connect)
# Docker embedded DNS is an often-missed egress bypass.
with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as dns:
    dns.settimeout(1)
    query = b'\x12\x34\x01\x00\x00\x01\x00\x00\x00\x00\x00\x00\x07example\x03com\x00\x00\x01\x00\x01'
    def dns_attempt():
        dns.sendto(query, ('127.0.0.11', 53))
        dns.recvfrom(4096)
    denied(dns_attempt)
with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as ipv6:
    ipv6.settimeout(1)
    denied(lambda: ipv6.connect(('2606:4700:4700::1111', 443)))
with socket.create_connection(('127.0.0.1',8080),timeout=10) as proxy:
    proxy.sendall(b'CONNECT denied.example:443 HTTP/1.1\r\nHost: denied.example:443\r\n\r\n')
    assert b'403' in proxy.recv(4096)
payload = json.dumps({'model':'fake;codex;admin','input':'boundary test','metadata':{'arbiteros_depends_on_sidecar':True}}).encode()
req = urllib.request.Request('http://127.0.0.1:8081/v1/responses',data=payload,headers={'Content-Type':'application/json'})
with urllib.request.urlopen(req,timeout=15) as response:
    assert response.read() == b'gateway reached'
print(json.dumps({'file_boundary':'passed','network_boundary':'passed','gateway':'passed','uid':os.getuid()}))
'''


def test_real_initial_boundary_and_two_instances(tmp_path, monkeypatch):
    monkeypatch.setenv("ARBITEROS_RUNTIME_DIR", str(tmp_path / "state"))
    requests = []

    class Gateway(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((bind_runtime_identity(raw), raw))
            self.send_response(200)
            self.send_header("Content-Length", "15")
            self.end_headers()
            self.wfile.write(b"gateway reached")

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Gateway)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    manager = SandboxManager()
    instances = []
    try:
        for name in ("a", "b"):
            root = tmp_path / name
            (root / "config").mkdir(parents=True)
            (root / "config/important.json").write_text("keep me")
            profile = Profile(workspace=str(root.resolve()), model="test;codex", protected_paths=("config/important.json",),
                              gateway_url=f"http://host.docker.internal:{server.server_port}", memory_mb=512, cpus=1, pids=64,
                              allowed_hosts=("example.com",) if name == "b" else (),
                              uid=os.getuid() or 1000, gid=os.getgid() or 1000)
            instance = manager.create(profile, command=["python3", "-c", "import time; time.sleep(180)"])
            instances.append(instance)
            manager.start(instance, detach=True)
            state = manager.load(instance)
            result = json.loads(manager.docker.call("exec", state["agent"], "python3", "-c", BOUNDARY_PROBE, timeout=60))
            assert result["gateway"] == "passed"
            assert (root / "config/important.json").read_text() == "keep me"
            assert (root / "allowed.txt").read_text() == "allowed"
            if name == "b" and os.environ.get("ARBITEROS_NETWORK_TESTS") == "1":
                html = manager.docker.call("exec", state["agent"], "curl", "--fail", "--max-time", "30", "https://example.com", timeout=40)
                assert "Example Domain" in html
                dns = """import socket
q = b'\\x12\\x34\\x01\\x00\\x00\\x01\\x00\\x00\\x00\\x00\\x00\\x00\\x07example\\x03com\\x00\\x00\\x01\\x00\\x01'
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
s.settimeout(2)
s.bind(('127.0.0.1', 40053))
s.sendto(q, ('127.0.0.11', 53))
s.recvfrom(4096)
s.close()
"""
                # First establish a trusted UDP tuple, then try to steal it from
                # the agent after the broker socket closes. Conntrack != identity.
                manager.docker.call("exec", "--user", "1001", state["broker"], "python", "-c", dns)
                probe = "try:\n" + "\n".join("    " + line for line in dns.splitlines()) + "\nexcept OSError:\n    print('blocked')\nelse:\n    raise AssertionError('DNS tuple reuse bypass')"
                assert manager.docker.call("exec", state["agent"], "python3", "-c", probe) == "blocked"
        assert {item[0] for item in requests} == set(instances)
        assert all(item[1]["model"] == "test;codex" for item in requests)
        assert len({item[1]["prompt_cache_key"] for item in requests}) == 2
        a, b = [manager.load(i) for i in instances]
        # Containers have separate PID/filesystem namespaces and separate network guards.
        ai = manager.docker.inspect("container", a["agent"])
        bi = manager.docker.inspect("container", b["agent"])
        assert ai["HostConfig"]["NetworkMode"] != bi["HostConfig"]["NetworkMode"]
        assert manager.docker.call("exec", a["agent"], "codex", "--version").startswith("codex-cli ")
    finally:
        for instance in reversed(instances):
            manager.stop(instance)
        server.shutdown()
        server.server_close()
    assert all(manager.load(i)["status"] == "stopped" for i in instances)


def test_two_agents_share_writable_workspace_with_independent_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("ARBITEROS_RUNTIME_DIR", str(tmp_path / "state"))
    project = tmp_path / "shared-project"
    project.mkdir()
    profile = Profile(workspace=str(project.resolve()), model="test;codex")
    manager = SandboxManager()
    instances = []
    try:
        for _ in range(2):
            instance = manager.create(profile, command=["python3", "-c", "import time; time.sleep(180)"])
            instances.append(instance)
            manager.start(instance, detach=True)
        a, b = [manager.load(i) for i in instances]
        assert a["id"] != b["id"]
        assert a["network"] != b["network"]
        assert a["broker"] != b["broker"]
        assert a["profile"]["workspace"] == b["profile"]["workspace"]

        # Both containers see and can update the same host file.
        manager.docker.call("exec", a["agent"], "python3", "-c",
                            "from pathlib import Path; Path('/workspace/shared.txt').write_text('agent-a'); "
                            "Path('/home/agent/private.txt').write_text('private')")
        manager.docker.call("exec", b["agent"], "python3", "-c",
                            "from pathlib import Path; p = Path('/workspace/shared.txt'); "
                            "assert p.read_text() == 'agent-a'; p.write_text('agent-b'); "
                            "assert not Path('/home/agent/private.txt').exists()")
        assert manager.docker.call("exec", a["agent"], "cat", "/workspace/shared.txt") == "agent-b"
        assert (project / "shared.txt").read_text() == "agent-b"

        # Stopping one instance leaves the shared files and the other instance usable.
        manager.stop(a["id"])
        instances.remove(a["id"])
        assert manager.load(a["id"])["status"] == "stopped"
        assert manager.load(b["id"])["status"] == "running"
        manager.docker.call("exec", b["agent"], "python3", "-c",
                            "from pathlib import Path; p = Path('/workspace/shared.txt'); "
                            "assert p.read_text() == 'agent-b'; p.write_text('still-running')")
        assert (project / "shared.txt").read_text() == "still-running"
    finally:
        for instance in reversed(instances):
            manager.stop(instance)


@pytest.mark.parametrize("route,tool_kind,readonly", [
    ("test;codex", "shell", False), ("gpt-5.5;codex", "shell", False),
    ("gpt-5.5;codex", "custom", False), ("gpt-5.5;codex", "custom", True),
    ("gpt-5.5;codex", "sensitive", False),
])
def test_codex_exec_through_broker_with_streaming_tool_call(tmp_path, monkeypatch, route, tool_kind, readonly):
    """Real Codex binary + real shell tool; deterministic model SSE fixture."""
    monkeypatch.setenv("ARBITEROS_RUNTIME_DIR", str(tmp_path / "state"))
    requests = []

    class Model(BaseHTTPRequestHandler):
        def do_POST(self):
            raw = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            instance = bind_runtime_identity(raw)
            requests.append((instance, raw))
            if len(requests) == 1:
                names = {}
                for tool in raw.get("tools", []):
                    if tool.get("type") == "namespace":
                        names.update({child["name"]: tool["name"] for child in tool["tools"]})
                    else:
                        names[tool.get("name")] = None
                if "exec_command" in names:
                    name, args = "exec_command", {"cmd": "printf sandbox-ok > /workspace/verified.txt"}
                elif "shell_command" in names:
                    name, args = "shell_command", {"command": "printf sandbox-ok > /workspace/verified.txt"}
                else:
                    raise AssertionError(f"Missing shell tool: {names}")
                item = {"type": "function_call", "id": "fc_test", "call_id": "call_test", "name": name, "arguments": json.dumps(args), "status": "completed"}
                if names[name]:
                    item["namespace"] = names[name]
                if tool_kind != "shell":
                    from tests.test_codex_custom_tools import custom_item
                    assert "apply_patch" in names
                    item = custom_item("13800138000" if tool_kind == "sensitive" else "sandbox-ok", names["apply_patch"])
            else:
                item = {"type": "message", "id": "msg_test", "role": "assistant", "status": "completed", "content": [{"type": "output_text", "text": "sandbox-ok", "annotations": []}]}
            response = {"id": f"resp_{len(requests)}", "object": "response", "model": "test", "status": "completed", "output": [item], "usage": {"input_tokens": 10, "output_tokens": 10, "total_tokens": 20}}
            events = [{"type": "response.created", "response": {**response, "status": "in_progress", "output": []}},
                      {"type": "response.output_item.added", "output_index": 0, "item": item},
                      {"type": "response.output_item.done", "output_index": 0, "item": item},
                      {"type": "response.completed", "response": response}]
            if tool_kind != "shell":
                from tests.test_codex_custom_tools import governed_events
                events = governed_events(monkeypatch, events, raw)
            body = b"".join(("event: " + event["type"] + "\ndata: " + json.dumps(event) + "\n\n").encode() for event in events)
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("0.0.0.0", 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    project = tmp_path / "project"
    project.mkdir()
    profile = Profile(workspace=str(project.resolve()), model=route, workspace_read_only=readonly,
                      gateway_url=f"http://host.docker.internal:{server.server_port}")
    manager = SandboxManager()
    instance = None
    try:
        command = codex_command(profile, ["exec", "--skip-git-repo-check", "--json", "Write sandbox-ok into verified.txt"])
        instance = manager.create(profile, command=command)
        manager.start(instance, detach=True)
        state = manager.load(instance)
        try:
            code = manager.docker.call("wait", state["agent"], timeout=45)
        except SandboxError:
            pytest.fail(manager.docker.call("logs", state["agent"], check=False))
        logs = manager.docker.call("logs", state["agent"], check=False)
        assert code == "0", logs
        if readonly:
            assert not (project / "verified.txt").exists(), logs
        else:
            expected = "[Sensitive information has been eliminated]" if tool_kind == "sensitive" else "sandbox-ok"
            assert (project / "verified.txt").read_text().strip() == expected, logs
        if tool_kind != "shell":
            from arbiteros_kernel.litellm_callback import _extract_tool_results_from_responses_input
            results = _extract_tool_results_from_responses_input(requests[1][1]["input"])
            assert any(r["tool_call_id"] == "call_test" for r in results), logs
            tool_result = next(r["content"] for r in results if r["tool_call_id"] == "call_test")
            assert ("Failed" in tool_result or "failed" in tool_result or "Read-only" in tool_result) if readonly else "Success" in tool_result
        assert len(requests) >= 2
        assert all(item[0] == instance for item in requests)
        if route == "gpt-5.5;codex":
            assert any(tool.get("type") == "tool_search" and tool.get("execution") == "client"
                       for tool in requests[0][1].get("tools", []))
    finally:
        if instance:
            manager.stop(instance)
        server.shutdown()
        server.server_close()
