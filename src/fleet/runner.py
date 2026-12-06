"""Direct local/SSH infrastructure commands. No playbooks or agent process management."""

import json
import os
import shlex
import subprocess
from functools import lru_cache

from .inventory import FleetError, root_dir

LIMA_PATH = 'PATH="$HOME/.local/bin:$HOME/.local/share/mise/shims:/opt/homebrew/bin:/usr/local/bin:$PATH"'


@lru_cache
def ssh_policy():
    return json.loads((root_dir() / "services/ssh/policy.json").read_text())


@lru_cache
def require_pq_ssh(binary):
    try:
        result = subprocess.run([binary, "-Q", "key"], capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise FleetError("cannot inspect the SSH client; run mise install") from error
    if ssh_policy()["publicKeyAlgorithm"] not in result.stdout.splitlines():
        raise FleetError("SSH client lacks final post-quantum signatures; use mise's OpenSSH 10.6p2+")
    return binary


def host_argv(host, command, *, interactive=False):
    if host.local:
        return command
    policy = ssh_policy()
    binary = require_pq_ssh(os.environ.get("FLEET_SSH", "ssh"))
    argv = [binary, "-a", "-o", "ForwardAgent=no", "-p", str(host.port),
            "-o", "PreferredAuthentications=publickey",
            "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"HostKeyAlgorithms={policy['publicKeyAlgorithm']}",
            "-o", f"PubkeyAcceptedAlgorithms={policy['publicKeyAlgorithm']}",
            "-o", f"KexAlgorithms={','.join(policy['kexAlgorithms'])}"]
    # Use the operator's selected agent, not a wildcard IdentityAgent setting
    # that may redirect SSH to an older or unrelated password-manager agent.
    if os.environ.get("SSH_AUTH_SOCK"):
        argv += ["-o", "IdentityAgent=SSH_AUTH_SOCK"]
    if interactive:
        argv += ["-t"]
    else:
        argv += ["-o", "BatchMode=yes", "-o", "ConnectTimeout=10"]
    if host.identity:
        argv += ["-i", host.identity, "-o", "IdentitiesOnly=yes"]
    destination = f"{host.user}@{host.address}" if host.user else host.address
    return argv + ["--", destination, shlex.join(command)]


def run(host, command, *, stdin=None, interactive=False):
    try:
        result = subprocess.run(
            host_argv(host, command, interactive=interactive),
            input=stdin, text=True, check=False,
        )
    except OSError as error:
        raise FleetError(f"cannot execute {command[0]}") from error
    if result.returncode:
        raise FleetError(f"command failed on {host.name} (exit {result.returncode})")


def probe(host, command):
    try:
        result = subprocess.run(
            host_argv(host, command), capture_output=True, text=True,
            check=False, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise FleetError(f"cannot reach {host.name}") from error
    if result.returncode:
        detail = result.stderr.strip()
        message = f"cannot query {host.name} (exit {result.returncode})"
        if detail:
            message += f": {detail[:2000]}"
        raise FleetError(message)
    return result.stdout


def lima_command(arguments, *, privileged=False):
    executable = 'sudo -n "$(command -v limactl)"' if privileged else "limactl"
    return ["sh", "-c", f"{LIMA_PATH}; exec {executable} {shlex.join(arguments)}"]


def instances(host):
    if host.backend == "incus":
        text = probe(host, ["sudo", "-n", "incus", "--project", host.project, "list", "--format", "json"])
        return [(entry["name"], entry["status"]) for entry in json.loads(text)]
    text = probe(host, lima_command(["list", "--json"]))
    return [
        (entry["name"], entry["status"])
        for entry in (json.loads(line) for line in text.splitlines() if line.strip())
        if entry["name"].startswith("fleet-")
    ]


def vm_state(host, vm):
    return dict(instances(host)).get(vm.instance, "Absent")
