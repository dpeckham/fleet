"""Offline safety checks; never connect to a real Incus host."""

import importlib.util
import json
import re
import subprocess
from copy import deepcopy
from pathlib import Path

import pytest
from fleet.inventory import BACKENDS

ROOT = Path(__file__).resolve().parents[1]


def load(relative):
    spec = importlib.util.spec_from_file_location(Path(relative).stem, ROOT / relative)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


initialise = load("services/rakazo/initialise.py")
configure = load("services/rakazo/configure.py")
discovery = load("scripts/discover-host.py")
compose_check = load("scripts/check-rakazo-compose.py")
health_check = load("services/rakazo/check_health.py")


def test_secrets_are_private_unique_and_stable(tmp_path):
    initialise.initialise(tmp_path)
    before = (tmp_path / "secrets.env").read_bytes()
    values = [line.split("=", 1)[1] for line in before.decode().splitlines()]
    assert len(set(values)) == len(initialise.SECRET_NAMES)
    assert all(len(value) == 64 for value in values)
    assert (tmp_path / "secrets.env").stat().st_mode & 0o777 == 0o600
    initialise.initialise(tmp_path)
    assert (tmp_path / "secrets.env").read_bytes() == before


def test_partial_secrets_fail_without_regeneration(tmp_path):
    path = tmp_path / "secrets.env"
    path.write_text("ENCRYPTION_KEY=do-not-rotate\n")
    path.chmod(0o600)
    with pytest.raises(ValueError, match="Incomplete"):
        initialise.initialise(tmp_path)
    assert path.read_text() == "ENCRYPTION_KEY=do-not-rotate\n"


def test_existing_public_secrets_fail(tmp_path):
    initialise.initialise(tmp_path)
    (tmp_path / "secrets.env").chmod(0o644)
    with pytest.raises(ValueError, match="private regular"):
        initialise.initialise(tmp_path)


def test_secret_symlink_rejected(tmp_path):
    target = tmp_path / "other"
    target.write_text("".join(f"{key}=secret\n" for key in initialise.SECRET_NAMES))
    target.chmod(0o600)
    (tmp_path / "secrets.env").symlink_to(target)
    with pytest.raises(ValueError, match="private regular"):
        initialise.initialise(tmp_path)


@pytest.mark.parametrize("origin", [
    "http://example.test", "https://user:pass@example.test", "https://example.test/path",
    "https://example.test?query", "https://example.test#fragment", "https://example.test:8443",
    "https://example.test\nEVIL=value", "https://example.test/$TOKEN",
])
def test_origin_rejects_unsafe_values(origin):
    with pytest.raises(ValueError):
        configure.site_config(origin)


def test_private_origin_is_runtime_only(tmp_path):
    configure.configure("https://bots.example.test/", tmp_path)
    assert (tmp_path / "site.env").stat().st_mode & 0o777 == 0o600
    assert "RAKAZO_HOST=bots.example.test\n" in (tmp_path / "site.env").read_text()
    assert "https://bots.example.test\n" in (tmp_path / "site.env").read_text()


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
    "services/rakazo/.env", "services/rakazo/.env.backup",
    "services/rakazo/secrets.env", "services/rakazo/site.env",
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
    "services/rakazo/.env.example", "services/rakazo/secrets.env.example",
    "infra/incus/infra.tfvars.example", "infra/incus/infra.tfvars.json.example",
])
def test_public_sources_and_templates_remain_trackable(name):
    result = subprocess.run(["git", "check-ignore", "--no-index", "--quiet", name], cwd=ROOT)
    assert result.returncode == 1, f"{name} must remain trackable"


def test_application_digest_matches_release_manifest():
    pin = json.loads((ROOT / "services/rakazo/upstream.json").read_text())
    overlay = (ROOT / "services/rakazo/compose.override.yaml").read_text()
    assert overlay.count(pin["appImage"]) == 4


def test_existing_mac_backend_is_preserved():
    assert (ROOT / "infra/lima/service.yaml").exists()
    assert "lima" in BACKENDS


@pytest.mark.parametrize("module,dependencies", [
    ("nix/host.nix", ["pkgs.coreutils", "pkgs.util-linux"]),
    ("nix/guests/rakazo.nix", ["pkgs.coreutils", "pkgs.systemd"]),
])
def test_privileged_helpers_declare_noninteractive_command_dependencies(module, dependencies):
    content = (ROOT / module).read_text()
    runtime_inputs = re.search(r"runtimeInputs = \[(.*?)\];", content, re.DOTALL).group(1).split()
    for dependency in dependencies:
        assert dependency in runtime_inputs


def test_compose_validator_rejects_unexpected_active_service():
    with pytest.raises(ValueError, match="Unexpected active"):
        compose_check.validate({"services": {"supervisor": {}}}, "synthetic")


@pytest.fixture
def compose_model():
    app_image = "example/app@sha256:synthetic"
    services = {name: {} for name in ("postgres", "data-init", "migrate", "api", "worker", "web")}
    for name in ("api", "worker", "migrate", "web"):
        services[name]["image"] = app_image
    for name in ("api", "worker"):
        services[name]["environment"] = {"SANDBOX_PROVIDER": "none", "MCP_STDIO_ENABLED": "false"}
    services["api"]["environment"]["SIGNUPS_ENABLED"] = "false"
    services["web"]["ports"] = [{"host_ip": "127.0.0.1", "target": 5173}]
    return {"services": services}, app_image


def test_compose_validator_accepts_restricted_model(compose_model):
    compose_check.validate(*compose_model)


@pytest.mark.parametrize("change, message", [
    ({"volumes": [{"type": "bind", "source": "/var/run/docker.sock"}]}, "host bind"),
    ({"ports": [{"host_ip": "0.0.0.0", "target": 5173}]}, "non-loopback"),
    ({"image": "example/app:latest"}, "pinned application"),
])
def test_compose_validator_rejects_expanded_access(compose_model, change, message):
    model, image = deepcopy(compose_model)
    model["services"]["web"].update(change)
    with pytest.raises(ValueError, match=message):
        compose_check.validate(model, image)


def test_compose_validator_rejects_computer_execution(compose_model):
    model, image = deepcopy(compose_model)
    model["services"]["worker"]["environment"]["SANDBOX_PROVIDER"] = "docker"
    with pytest.raises(ValueError, match="unintended execution"):
        compose_check.validate(model, image)


@pytest.fixture
def healthy_services():
    return [
        {"Service": name, "State": "running", "Health": "healthy"}
        for name in ("postgres", "api", "worker", "web")
    ] + [
        {"Service": name, "State": "exited", "ExitCode": 0}
        for name in ("migrate", "data-init")
    ]


def test_readiness_accepts_array_and_ndjson(healthy_services):
    health_check.check(json.dumps(healthy_services))
    health_check.check("\n".join(json.dumps(row) for row in healthy_services))


def test_readiness_rejects_unhealthy_worker(healthy_services):
    healthy_services[2]["Health"] = "unhealthy"
    with pytest.raises(ValueError, match="worker"):
        health_check.check(json.dumps(healthy_services))


def test_readiness_rejects_failed_migration(healthy_services):
    healthy_services[4]["ExitCode"] = 1
    with pytest.raises(ValueError, match="migrate"):
        health_check.check(json.dumps(healthy_services))


def test_readiness_rejects_missing_services():
    with pytest.raises(ValueError, match="six"):
        health_check.check("[]")
