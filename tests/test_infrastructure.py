"""Offline safety checks; never connect to a real Incus host."""

import importlib.util
import json
import re
import subprocess
from pathlib import Path

import pytest
from fleet.inventory import BACKENDS

ROOT = Path(__file__).resolve().parents[1]


def load(relative):
    spec = importlib.util.spec_from_file_location(Path(relative).stem, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


discovery = load("scripts/discover-host.py")


def test_hardware_discovery_supports_both_host_platforms():
    assert "cpu" in discovery.commands("Linux")
    assert discovery.commands("Darwin")["hardware"][0] == "system_profiler"
    with pytest.raises(ValueError):
        discovery.commands("unsupported")


def test_hardware_inventory_private_and_no_overwrite(tmp_path):
    tmp_path.chmod(0o700)
    path = tmp_path / "hardware.json"
    discovery.write_private(path, {"serial": "synthetic"})
    assert path.stat().st_mode & 0o777 == 0o600
    assert json.loads(path.read_text()) == {"serial": "synthetic"}
    with pytest.raises(FileExistsError):
        discovery.write_private(path, {})


def test_hardware_inventory_refuses_public_directory(tmp_path):
    tmp_path.chmod(0o755)
    with pytest.raises(ValueError, match="0700"):
        discovery.write_private(tmp_path / "hardware.json", {})


@pytest.mark.parametrize("name", [
    "private/hardware.json", "private/host.nix", "private/hardware-configuration.nix",
    "private/infra.tfvars", "infra/incus/terraform.tfstate",
    "infra/incus/terraform.tfstate.backup", "infra/incus/real.tfvars",
    "infra/incus/.terraform/providers/example", "private/apply.tfplan",
    "services/orca/.env", "services/orca/.env.backup",
    "services/orca/secrets.env", "services/orca/site.env",
    "nested/private/host.nix", "fleet.toml.backup", "fleet.private.toml",
    "hardware.json", "host-settings.json", "hardware-configuration.nix", "host.nix",
    "nested/hardware-configuration.nix", "mise.local.toml", ".mise.local.toml",
    "admin.pub", "admin.key", "admin.pem", "admin.p12", "admin.pfx", "admin.ppk",
    "id_ed25519", "id_rsa", "id_ecdsa", "id_mldsa44_ed25519",
    ".ssh/config", ".incus/config.yml", ".lima/guest/diffdisk",
    "infra/incus/real.tfvars.backup", "infra/incus/apply.tfplan.json",
    "infra/incus/terraform.tfstate.backup", "infra/incus/.terraform.tfstate.lock.info",
    "infra/incus/changes.plan", "infra/incus/changes.plan.json", "infra/incus/tfplan",
    ".terraformrc", "terraform.rc", ".tofurc", "tofu.rc",
    "infra/incus/override.tf", "infra/incus/override.tf.json",
    "infra/incus/local_override.tf", "infra/incus/local_override.tf.json",
    "result", "result-image", "guest.qcow2", "guest.qcow2.backup", "installer.iso",
    "guest.img", "guest.raw", "metadata.tar.xz",
    ".venv/bin/python", "__pycache__/module.pyc", ".pytest_cache/state",
    ".ruff_cache/state", ".mypy_cache/state", ".coverage", ".coverage.local",
    "coverage.xml", "htmlcov/index.html", "build/output", "dist/package.whl",
    "fleet.egg-info/metadata", "bootstrap.log", ".DS_Store", "._hardware.json",
])
def test_private_artifacts_are_git_ignored(name):
    result = subprocess.run(["git", "check-ignore", "--no-index", "--quiet", name], cwd=ROOT)
    assert result.returncode == 0, f"{name} is not ignored"


@pytest.mark.parametrize("name", [
    "fleet.toml.example", "nix/fixtures/hardware-configuration.nix",
    "nix/fixtures/host.nix", "infra/incus/.terraform.lock.hcl", "flake.lock",
    "uv.lock", "mise.toml", "infra/incus/main.tf", "infra/lima/service.yaml",
    "services/orca/upstream.json", "services/orca/.env.example",
    "infra/incus/infra.tfvars.example", "infra/incus/infra.tfvars.json.example",
])
def test_public_sources_and_templates_remain_trackable(name):
    result = subprocess.run(["git", "check-ignore", "--no-index", "--quiet", name], cwd=ROOT)
    assert result.returncode == 1, f"{name} must remain trackable"


def test_orca_release_is_pinned_by_version_and_content_hash():
    pin = json.loads((ROOT / "services/orca/upstream.json").read_text())
    assert re.fullmatch(r"\d+\.\d+\.\d+", pin["version"])
    assert re.fullmatch(r"sha256-[A-Za-z0-9+/]{43}=", pin["hash"])
    package = (ROOT / "nix/packages/orca-server.nix").read_text()
    # The moving "latest" release must never be what gets deployed.
    assert "releases/download/v${pin.version}/" in package
    assert "latest" not in package
    # Orca refuses to start when its files differ from the release.
    assert "dontFixup = true;" in package and "patchelf" not in package.lower()
    assert "programs.nix-ld.enable = true;" in (ROOT / "nix/guests/orca.nix").read_text()


def test_orca_guest_keeps_agents_away_from_root_and_the_network_edge():
    guest = (ROOT / "nix/guests/orca.nix").read_text()
    assert "security.sudo.enable = false;" in guest
    assert "services.openssh.enable = lib.mkForce false;" in guest
    assert "extraGroups" not in guest
    # The server port is opened on the tailnet interface only, never globally.
    assert "networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ port ];" in guest
    assert "networking.firewall.allowedTCPPorts" not in guest
    assert "--refuse-public" in guest


def test_orca_guest_makes_mise_tools_visible_outside_interactive_shells():
    guest = (ROOT / "nix/guests/orca.nix").read_text()
    assert "pkgs.mise" in guest
    # Agents run commands without a prompt, so prompt-time activation alone is not enough.
    assert "mise activate bash --shims" in guest
    assert "environment.loginShellInit" in guest
    # Without this, mise on NixOS builds Node and Python from source on every install.
    assert 'environment.variables.MISE_ALL_COMPILE = "false";' in guest


def test_every_coding_agent_is_pinned_and_downloads_are_checksummed():
    import tomllib
    tools = tomllib.loads((ROOT / "services/orca/agents.toml").read_text())["tools"]
    assert {"claude", "codex", "opencode", "pi", "http:agy"} <= set(tools)
    for name, request in tools.items():
        version = request if isinstance(request, str) else request["version"]
        assert re.fullmatch(r"\d+\.\d+\.\d+", version), f"{name} must name an exact version, not {version!r}"
        if name.startswith("http:"):
            # A direct download has no registry behind it: the digest is the only check.
            for platform in request["platforms"].values():
                assert platform["url"].startswith("https://") and version in platform["url"]
                assert re.fullmatch(r"sha512:[0-9a-f]{128}|sha256:[0-9a-f]{64}", platform["checksum"])


def test_orca_guest_installs_the_declared_agents_without_bouncing_the_server():
    guest = (ROOT / "nix/guests/orca.nix").read_text()
    assert 'environment.etc."mise/config.toml".source = ../../services/orca/agents.toml;' in guest
    assert "systemd.user.services.orca-agents" in guest
    # An update restarts the Orca server only when its own definition changed.
    assert 'FLEET_ORCA_SERVE = "${serve}";' in guest
    assert 'if [ "$running" != "${serve}" ]; then' in guest
    assert "incus exec orca -- fleet-orca reconcile" in (ROOT / "nix/host.nix").read_text()
    assert "fleet-orca restart" not in (ROOT / "nix/host.nix").read_text()


def test_orca_terminal_cap_follows_the_guest_size_not_a_fixed_number():
    guest = (ROOT / "nix/guests/orca.nix").read_text()
    # VM sizing is a private setting; a fixed cap here would silently disagree with it.
    assert 'export ORCA_TERMINAL_MEMORY_MAX="$(( total_kb / 2 ))K"' in guest
    assert not re.search(r'ORCA_TERMINAL_MEMORY_MAX\s*=\s*"?[0-9]', guest)


def test_orca_vm_gets_only_a_root_disk_and_a_private_nic():
    infra = (ROOT / "infra/incus/main.tf").read_text()
    profile = infra[infra.index('resource "incus_profile" "orca"'):infra.index('resource "incus_image" "orca"')]
    assert re.findall(r'type = "(\w+)"', profile) == ["nic", "disk"]
    # No host path, socket or device may be passed into the agent VM.
    assert not re.search(r"^\s*source\s*=", profile, re.MULTILINE)


def test_existing_mac_backend_is_preserved():
    assert (ROOT / "infra/lima/service.yaml").exists()
    assert "lima" in BACKENDS


@pytest.mark.parametrize("module,helper,dependencies", [
    ("nix/host.nix", "fleet-orca-update", ["pkgs.coreutils", "pkgs.util-linux"]),
    ("nix/guests/orca.nix", "fleet-orca", ["pkgs.coreutils", "pkgs.util-linux", "pkgs.systemd"]),
    ("nix/guests/orca.nix", "fleet-orca-deploy-key", ["pkgs.coreutils", "pkgs.openssh", "pkgs.git"]),
])
def test_privileged_helpers_declare_noninteractive_command_dependencies(module, helper, dependencies):
    content = (ROOT / module).read_text()
    # incus exec gives a helper a bare PATH, so each must name what it calls.
    declared = content[content.index(f'name = "{helper}";'):]
    runtime_inputs = re.search(r"runtimeInputs = \[(.*?)\];", declared, re.DOTALL).group(1).split()
    for dependency in dependencies:
        assert dependency in runtime_inputs
