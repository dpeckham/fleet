"""Infrastructure CLI contracts; never mutate a real host or VM."""

import json
from types import SimpleNamespace

import click
import pytest
from click.testing import CliRunner

from fleet import runner
from fleet.cli import cli
from fleet.inventory import FleetError, Host, Inventory, VM


def command_paths(group=cli, prefix=()):
    for name, command in group.commands.items():
        yield (*prefix, name)
        if isinstance(command, click.Group):
            yield from command_paths(command, (*prefix, name))


@pytest.mark.parametrize("path", [()] + list(command_paths()), ids=" ".join)
@pytest.mark.parametrize("flag", ["--help", "-h"])
def test_help(path, flag):
    result = CliRunner().invoke(cli, [*path, flag])
    assert result.exit_code == 0, result.output
    assert "Usage:" in result.output and "Examples:" in result.output


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    path = tmp_path / "fleet.toml"
    monkeypatch.setenv("FLEET_CONFIG", str(path))
    value = Inventory(path)
    value.set_host(Host("mac", "lima"))
    value.set_host(Host("linux", "incus", "host.example", "operator"))
    value.set_vm(VM("service", "mac"))
    return value


def test_inventory_is_private_and_stable(inventory):
    assert inventory.path.stat().st_mode & 0o777 == 0o600
    first = inventory.path.read_text()
    inventory.set_host(Host("mac", "lima"))
    assert inventory.path.read_text() == first
    assert Inventory(inventory.path).vm("service")[1].instance == "fleet-service"


def test_inventory_preserves_comments(inventory):
    inventory.path.write_text("# operator note\n" + inventory.path.read_text())
    Inventory(inventory.path).set_vm(VM("second", "mac"))
    assert inventory.path.read_text().startswith("# operator note")


def test_old_repo_inventory_is_not_silently_rewritten(tmp_path):
    path = tmp_path / "fleet.toml"
    path.write_text('[repo.old]\nurl="https://example.test/repo"\n')
    path.chmod(0o600)
    original = path.read_bytes()
    with pytest.raises(FleetError, match="migrate"):
        Inventory(path)
    assert path.read_bytes() == original


def test_public_inventory_is_rejected(inventory):
    inventory.path.chmod(0o644)
    with pytest.raises(FleetError, match="chmod 600"):
        Inventory(inventory.path)


@pytest.mark.parametrize("address,user", [
    ("-oProxyCommand=x", ""), ("host;touch", "operator"), ("host", "user$command"),
    ("host", "root"), ("local", "operator"), ("host\nother", ""),
])
def test_unsafe_connections_rejected(address, user):
    with pytest.raises(FleetError):
        Host("box", "lima", address, user)


def test_linux_provisioning_has_one_owner(inventory):
    with pytest.raises(FleetError, match="OpenTofu"):
        inventory.set_vm(VM("wrong", "linux"))


def test_registration_never_touches_hosts(inventory, monkeypatch):
    monkeypatch.setattr(runner, "run", lambda *a, **k: pytest.fail("changed a host"))
    result = CliRunner().invoke(cli, ["host", "add", "other", "--backend", "lima"])
    assert result.exit_code == 0, result.output
    assert Inventory(inventory.path).host("other").local


def test_vm_create_is_isolated_and_has_no_application_bootstrap(inventory, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "vm_state", lambda *a: "Absent")
    monkeypatch.setattr(runner, "run", lambda host, command, **kw: calls.append((command, kw)))
    result = CliRunner().invoke(cli, ["vm", "create", "service"])
    assert result.exit_code == 0, result.output
    command, options = calls[0]
    assert "--plain" in command[-1] and "--mount-none" in command[-1]
    assert "repository" in options["stdin"]
    assert len(calls) == 2  # create + start, nothing executed in the guest


def test_vm_create_does_not_replace_existing_disk(inventory, monkeypatch):
    monkeypatch.setattr(runner, "vm_state", lambda *a: "Running")
    monkeypatch.setattr(runner, "run", lambda *a, **k: pytest.fail("replaced an existing VM"))
    assert CliRunner().invoke(cli, ["vm", "create", "service"]).exit_code == 0


def test_vm_error_state_is_not_forced(inventory, monkeypatch):
    monkeypatch.setattr(runner, "vm_state", lambda *a: "Broken")
    monkeypatch.setattr(runner, "run", lambda *a, **k: pytest.fail("forced a restart"))
    assert CliRunner().invoke(cli, ["vm", "create", "service"]).exit_code == 1


def test_destroy_requires_authorization(inventory, monkeypatch):
    monkeypatch.setattr(runner, "vm_state", lambda *a: pytest.fail("queried after declined approval"))
    result = CliRunner().invoke(cli, ["vm", "destroy", "service"], input="n\n")
    assert result.exit_code != 0


def test_destroy_applies_only_to_named_vm(inventory, monkeypatch):
    calls = []
    monkeypatch.setattr(runner, "vm_state", lambda *a: "Stopped")
    monkeypatch.setattr(runner, "run", lambda host, command, **kw: calls.append(command))
    result = CliRunner().invoke(cli, ["vm", "destroy", "service", "--yes"])
    assert result.exit_code == 0, result.output
    assert len(calls) == 1 and calls[0][-1].endswith("delete --force fleet-service")


def test_status_never_enters_a_guest(inventory, monkeypatch):
    monkeypatch.setattr(runner, "instances", lambda host: [("fleet-service", "Running")])
    monkeypatch.setattr(runner, "run", lambda *a, **k: pytest.fail("entered a guest"))
    result = CliRunner().invoke(cli, ["status", "--json"])
    rows = [json.loads(line) for line in result.output.splitlines()]
    assert result.exit_code == 0 and len(rows) == 2
    assert all(set(row) == {"host", "backend", "instance", "state"} for row in rows)


def test_status_reports_query_failure_without_corrupting_json(inventory, monkeypatch):
    def fail(host):
        raise FleetError("Permission denied (publickey).")

    monkeypatch.setattr(runner, "instances", fail)
    result = CliRunner().invoke(cli, ["status", "--json"])
    assert "Permission denied (publickey)." in result.stderr
    rows = [json.loads(line) for line in result.stdout.splitlines()]
    assert len(rows) == 2
    assert all(row["state"] == "unreachable" for row in rows)


def test_probe_preserves_ssh_or_sudo_diagnostic(monkeypatch):
    monkeypatch.setattr(runner.subprocess, "run", lambda *a, **k: SimpleNamespace(
        returncode=1, stdout="", stderr="sudo: a password is required\n",
    ))
    with pytest.raises(FleetError, match="sudo: a password is required"):
        runner.probe(Host("local", "lima"), ["false"])


HYBRID_KEX = ["mlkem768x25519-sha256", "sntrup761x25519-sha512", "sntrup761x25519-sha512@openssh.com"]
CLASSICAL_KEX = ["curve25519-sha256", "ecdh-sha2-nistp256"]


def test_ssh_pins_policy_algorithms_and_disables_agent_forwarding(monkeypatch):
    monkeypatch.setattr(runner, "client_algorithms", lambda binary: (
        "ssh-mldsa44-ed25519,ssh-ed25519", "mlkem768x25519-sha256",
    ))
    argv = runner.host_argv(Host("mac", "lima", "host.example", "operator"), ["echo", "a; b"])
    assert "ForwardAgent=no" in argv and "-a" in argv
    assert "StrictHostKeyChecking=yes" in argv
    assert "PreferredAuthentications=publickey" in argv
    assert "ControlPath=none" in argv
    assert "HostKeyAlgorithms=ssh-mldsa44-ed25519,ssh-ed25519" in argv
    assert "PubkeyAcceptedAlgorithms=ssh-mldsa44-ed25519,ssh-ed25519" in argv
    assert "KexAlgorithms=mlkem768x25519-sha256" in argv
    assert argv[-1] == "echo 'a; b'"


@pytest.fixture
def ssh_client(monkeypatch):
    """A synthetic client that answers `ssh -Q key` and `ssh -Q kex`."""
    def install(*, key, kex):
        answers = {"key": key, "kex": kex}
        monkeypatch.setattr(runner.subprocess, "run", lambda argv, **options: SimpleNamespace(
            stdout="".join(f"{name}\n" for name in answers[argv[2]]),
        ))
        return "synthetic-ssh"

    runner.client_algorithms.cache_clear()
    yield install
    runner.client_algorithms.cache_clear()


def test_current_client_prefers_post_quantum_signatures(ssh_client):
    binary = ssh_client(key=["ssh-ed25519", "ssh-rsa", "ssh-mldsa44-ed25519"], kex=CLASSICAL_KEX + HYBRID_KEX)
    assert runner.client_algorithms(binary) == ("ssh-mldsa44-ed25519,ssh-ed25519", ",".join(HYBRID_KEX))


def test_apple_client_uses_ed25519_signatures_over_hybrid_key_exchange(ssh_client):
    binary = ssh_client(key=["ssh-ed25519", "ssh-mldsa44-ed25519@openssh.com"], kex=CLASSICAL_KEX + HYBRID_KEX)
    assert runner.client_algorithms(binary) == ("ssh-ed25519", ",".join(HYBRID_KEX))


def test_client_is_never_offered_an_algorithm_it_does_not_know(ssh_client):
    binary = ssh_client(key=["ssh-ed25519"], kex=CLASSICAL_KEX + ["sntrup761x25519-sha512@openssh.com"])
    assert runner.client_algorithms(binary) == ("ssh-ed25519", "sntrup761x25519-sha512@openssh.com")


def test_client_without_a_policy_key_exchange_is_rejected(ssh_client):
    binary = ssh_client(key=["ssh-ed25519", "ssh-mldsa44-ed25519"], kex=CLASSICAL_KEX)
    with pytest.raises(FleetError, match="lacks every key-exchange algorithm"):
        runner.client_algorithms(binary)


def test_client_without_a_policy_signature_is_rejected(ssh_client):
    binary = ssh_client(key=["ssh-rsa", "sk-ssh-ed25519@openssh.com"], kex=HYBRID_KEX)
    with pytest.raises(FleetError, match="lacks every signature algorithm"):
        runner.client_algorithms(binary)


@pytest.mark.parametrize("socket", ["", "/synthetic/managed-agent.sock"])
def test_ssh_uses_explicitly_selected_agent(monkeypatch, socket):
    monkeypatch.setattr(runner, "client_algorithms", lambda binary: ("ssh-ed25519", "mlkem768x25519-sha256"))
    monkeypatch.setenv("SSH_AUTH_SOCK", socket)
    argv = runner.host_argv(Host("remote", "incus", "host.example", "operator"), ["true"])
    assert ("IdentityAgent=SSH_AUTH_SOCK" in argv) == bool(socket)
