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


def client_supports(binary, query):
    try:
        result = subprocess.run([binary, "-Q", query], capture_output=True, text=True, check=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as error:
        raise FleetError("cannot inspect the SSH client; run mise install") from error
    return set(result.stdout.split())


@lru_cache
def client_algorithms(binary):
    """Narrow the policy to what this client implements: (signatures, key exchanges).

    OpenSSH refuses an option that names an algorithm it does not know, so each
    value is the policy's list, in policy order, without algorithms this client
    does not implement. ssh-mldsa44-ed25519 stays first, so a client that has it
    still prefers it. ssh-ed25519 is the signature an older client can use.
    Key exchange keeps the policy order, which prefers the hybrid algorithms.
    """
    policy = ssh_policy()
    keys, exchanges = client_supports(binary, "key"), client_supports(binary, "kex")
    signatures = [entry["algorithm"] for entry in policy["signatures"] if entry["algorithm"] in keys]
    kex = [name for name in policy["kexAlgorithms"] if name in exchanges]
    if not kex:
        raise FleetError("SSH client lacks every key-exchange algorithm in the SSH policy; use mise's OpenSSH")
    if not signatures:
        raise FleetError("SSH client lacks every signature algorithm in the SSH policy; use mise's OpenSSH")
    return ",".join(signatures), ",".join(kex)


def host_argv(host, command, *, interactive=False):
    if host.local:
        return command
    binary = os.environ.get("FLEET_SSH", "ssh")
    signatures, kex = client_algorithms(binary)
    argv = [binary, "-a", "-o", "ForwardAgent=no", "-p", str(host.port),
            "-o", "PreferredAuthentications=publickey",
            "-o", "ControlMaster=no", "-o", "ControlPath=none",
            "-o", "PasswordAuthentication=no", "-o", "KbdInteractiveAuthentication=no",
            "-o", "StrictHostKeyChecking=yes",
            "-o", f"HostKeyAlgorithms={signatures}",
            "-o", f"PubkeyAcceptedAlgorithms={signatures}",
            "-o", f"KexAlgorithms={kex}"]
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


def probe(host, command, *, stdin=None, timeout=60, binary=False):
    data = stdin.encode() if binary and isinstance(stdin, str) else stdin
    try:
        result = subprocess.run(
            host_argv(host, command), input=data, capture_output=True,
            text=not binary, check=False, timeout=timeout,
        )
    except OSError as error:
        raise FleetError(f"cannot reach {host.name}") from error
    except subprocess.TimeoutExpired as error:
        raise FleetError(f"{host.name} did not finish within {timeout}s") from error
    if result.returncode:
        detail = result.stderr
        if isinstance(detail, bytes):
            detail = detail.decode("utf-8", "replace")
        detail = detail.strip()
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
