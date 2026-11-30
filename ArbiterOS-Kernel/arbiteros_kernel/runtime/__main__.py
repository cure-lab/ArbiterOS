"""python -m arbiteros_kernel.runtime: managed agent lifecycle."""

from __future__ import annotations

import argparse
import json
import os
import sys

from .identity import instance_path
from .manager import SandboxManager, codex_command
from .profile import Profile, SandboxError


def parse_config_changes(values: list[str]) -> dict:
    patch = {}
    for assignment in values:
        key, sep, raw = assignment.partition("=")
        if not sep or not key or key in patch:
            raise SandboxError("Use distinct field=value assignments")
        if key in {"allowed_hosts", "allowed_ports", "protected_paths"} and not raw.startswith("["):
            value = raw.split(",") if raw else []
            if key == "allowed_ports":
                value = [int(port) for port in value]
        else:
            try:
                value = json.loads(raw)
            except ValueError:
                if raw.startswith(("[", "{")):
                    raise SandboxError(f"Invalid JSON value for {key}")
                value = raw
        patch[key] = value
    return patch


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Run Codex inside an ArbiterOS-owned sandbox")
    commands = root.add_subparsers(dest="action", required=True)
    commands.add_parser("doctor", help="Check Docker capabilities")
    build = commands.add_parser("build", help="Build trusted broker and Codex images")
    build.add_argument("--codex-version", default="0.133.0")
    validate = commands.add_parser("validate", help="Validate initial permissions without launching")
    validate.add_argument("profile")
    run = commands.add_parser("run", help="Run an isolated Codex session; initial restrictions apply before startup")
    run.add_argument("--detach", action="store_true", help="Leave a noninteractive agent running; stop explicitly afterwards")
    run.add_argument("--gateway-key-env", default="ARBITEROS_GATEWAY_API_KEY", help="Host env var for the Gateway API key (never passed to the agent)")
    run.add_argument("profile")
    run.add_argument("agent_args", nargs=argparse.REMAINDER, help="Arguments for Codex, e.g. -- exec 'Run the tests'")
    commands.add_parser("list", help="List instances and live container status")
    update = commands.add_parser("set", help="Change live network/resource limits without restarting the agent")
    update.add_argument("instance_id")
    update.add_argument("changes", nargs="+", help="field=value; lists may be comma-separated or JSON arrays")
    for action in ("status", "stop", "logs", "config"):
        sub = commands.add_parser(action)
        sub.add_argument("instance_id")
    return root


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    manager = SandboxManager()
    try:
        if args.action == "doctor":
            print(json.dumps(manager.doctor(), indent=2))
        elif args.action == "build":
            manager.build(args.codex_version)
        elif args.action == "validate":
            from .identity import state_root
            from .manager import PACKAGE
            profile = Profile.load(args.profile)
            profile.validate(control_roots=(state_root(), PACKAGE.parents[1]))
            print(json.dumps(profile.to_dict(), ensure_ascii=False, indent=2))
        elif args.action == "run":
            profile = Profile.load(args.profile)
            extra = args.agent_args
            if extra[:1] == ["--"]:
                extra = extra[1:]
            if args.detach and not extra:
                raise SandboxError("Detached mode requires a noninteractive Codex command, e.g. -- exec 'Run the tests'")
            instance_id = manager.create(profile, command=codex_command(profile, extra), tty=sys.stdin.isatty() and not args.detach,
                                         gateway_key=os.environ.get(args.gateway_key_env, ""))
            print(f"Sandbox: {instance_id}", flush=True)
            try:
                return manager.start(instance_id, detach=args.detach)
            except BaseException:
                manager.stop(instance_id)
                raise
        elif args.action == "list":
            for state in manager.list():
                current = manager.status(state["id"])
                print(f"{current['id']}  {current['status']}  agent={current['agent_state']}  broker={current['broker_state']}  {current['profile']['workspace']}")
        elif args.action == "status":
            print(json.dumps(manager.status(args.instance_id), ensure_ascii=False, indent=2))
        elif args.action == "config":
            print(json.dumps(manager.configuration(args.instance_id), ensure_ascii=False, indent=2))
        elif args.action == "set":
            result = manager.update_config(args.instance_id, parse_config_changes(args.changes))
            print(json.dumps(result, ensure_ascii=False, indent=2))
            print("Live configuration applied. Agent not restarted; source profile file unchanged.")
        elif args.action == "stop":
            manager.stop(args.instance_id)
            print(f"Stopped {args.instance_id}; project files retained")
        elif args.action == "logs":
            state = manager.load(args.instance_id)
            path = instance_path(args.instance_id)
            print((path / "events.jsonl").read_text())
            if state["status"] == "stopped":
                print((path / "network.jsonl").read_text() if (path / "network.jsonl").exists() else "")
            else:
                manager._assert_owned(state, "container", "broker")
                print(manager.docker.call("logs", state["broker"], check=False))
        return 0
    except (SandboxError, OSError, ValueError) as exc:
        print(f"Sandbox error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
