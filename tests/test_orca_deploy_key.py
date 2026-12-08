"""Run the guest's deploy-key script in a scratch home; nothing touches GitHub."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "services/orca/deploy-key.sh"


def real_tools():
    """A PATH of real binaries: mise's shims depend on the real HOME, which these tests replace."""
    directories = []
    for tool in ("git", "ssh-keygen"):
        for candidate in (shutil.which(tool), f"/usr/bin/{tool}"):
            if candidate and "/shims/" not in candidate and Path(candidate).exists():
                directories.append(str(Path(candidate).parent))
                break
    return os.pathsep.join(dict.fromkeys([*directories, "/usr/bin", "/bin"]))


BASH = "/bin/bash" if Path("/bin/bash").exists() else shutil.which("bash")
TOOLS = real_tools()


def run(home, *arguments):
    return subprocess.run(
        [BASH, str(SCRIPT), *arguments], capture_output=True, text=True,
        env={"HOME": str(home), "PATH": TOOLS},
    )


def git(home, *arguments):
    return subprocess.run(
        ["git", *arguments], capture_output=True, text=True, check=True,
        env={"HOME": str(home), "PATH": TOOLS},
    ).stdout


def mode(path):
    return path.stat().st_mode & 0o777


def test_creates_a_private_key_and_prints_only_its_public_half(tmp_path):
    result = run(tmp_path, "example-owner/example.repo")
    assert result.returncode == 0, result.stderr
    key = tmp_path / ".ssh/deploy/example-owner--example.repo"
    assert result.stdout == key.with_name(key.name + ".pub").read_text()
    assert result.stdout.startswith("ssh-ed25519 ") and result.stdout.count("\n") == 1
    assert "PRIVATE KEY" not in result.stdout + result.stderr
    assert mode(key) == 0o600
    assert mode(tmp_path / ".ssh") == mode(tmp_path / ".ssh/deploy") == 0o700


def test_ssh_offers_only_that_key_and_checks_github_host_identity(tmp_path):
    run(tmp_path, "example-owner/example")
    assert (tmp_path / ".ssh/config").read_text().splitlines()[0] == "Include config.d/*"
    stanza = (tmp_path / ".ssh/config.d/example-owner--example").read_text()
    assert stanza.splitlines()[0] == "Host github-example-owner--example"
    for line in (
        "HostName github.com", "HostKeyAlias github.com", "User git", "IdentitiesOnly yes",
        f"IdentityFile {tmp_path}/.ssh/deploy/example-owner--example",
    ):
        assert f"    {line}\n" in stanza
    assert "StrictHostKeyChecking" not in stanza


@pytest.mark.parametrize("url", [
    "git@github.com:example-owner/example.git", "git@github.com:example-owner/example",
    "ssh://git@github.com/example-owner/example.git", "https://github.com/example-owner/example.git",
])
def test_ordinary_github_urls_are_routed_through_the_repository_key(tmp_path, url):
    run(tmp_path, "example-owner/example")
    resolved = git(tmp_path, "ls-remote", "--get-url", url).strip()
    assert resolved.startswith("git@github-example-owner--example:example-owner/example")


def test_another_repository_is_left_alone(tmp_path):
    run(tmp_path, "example-owner/example")
    url = "git@github.com:example-owner/other.git"
    assert git(tmp_path, "ls-remote", "--get-url", url).strip() == url


def test_running_again_keeps_the_key_and_does_not_duplicate_settings(tmp_path):
    first = run(tmp_path, "example-owner/example")
    second = run(tmp_path, "example-owner/example.git")
    assert second.returncode == 0 and second.stdout == first.stdout
    assert (tmp_path / ".ssh/config").read_text().count("Include config.d/*") == 1
    rewrites = git(tmp_path, "config", "--global", "--get-regexp", r"^url\..*\.insteadof$")
    assert len(rewrites.splitlines()) == 3


def test_each_repository_gets_its_own_key_and_alias(tmp_path):
    first = run(tmp_path, "example-owner/one")
    second = run(tmp_path, "example-owner/two")
    assert first.stdout.split()[1] != second.stdout.split()[1]
    assert sorted(path.name for path in (tmp_path / ".ssh/config.d").iterdir()) == [
        "example-owner--one", "example-owner--two",
    ]


def test_existing_ssh_configuration_is_kept_below_the_include(tmp_path):
    (tmp_path / ".ssh").mkdir(mode=0o700)
    (tmp_path / ".ssh/config").write_text("Host elsewhere\n    User someone\n")
    run(tmp_path, "example-owner/example")
    assert (tmp_path / ".ssh/config").read_text() == (
        "Include config.d/*\nHost elsewhere\n    User someone\n"
    )


@pytest.mark.parametrize("arguments", [
    (), ("example",), ("a/b/c",), ("../example",), ("example-owner/..",), ("example-owner/.",),
    ("-owner/example",), ("example-owner/exa mple",), ("example-owner/example;id",),
    ("example-owner/$(id)",), ("example-owner/example", "extra"), ("example-owner/",),
])
def test_anything_but_one_owner_and_repository_is_refused_without_side_effects(tmp_path, arguments):
    result = run(tmp_path, *arguments)
    assert result.returncode == 1 and result.stderr.startswith("Usage: ")
    assert result.stdout == "" and list(tmp_path.iterdir()) == []


def test_guest_packages_the_script_and_pins_github_host_key():
    guest = (ROOT / "nix/guests/orca.nix").read_text()
    assert "builtins.readFile ../../services/orca/deploy-key.sh" in guest
    # Agents must never be asked whether to trust a host; the key is GitHub's published one.
    assert 'programs.ssh.knownHosts."github.com".publicKey' in guest
    assert "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl" in guest
