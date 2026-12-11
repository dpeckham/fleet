"""Ubuntu autoinstall and provisioning. No ISO boot, disk write, or live host."""

import io
import json
import shutil
import stat
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest
import tomlkit
from click.testing import CliRunner

from fleet.cli import cli
from fleet.inventory import FleetError, Host, Inventory, OS_BY_BACKEND, VM
from fleet.ubuntu import (
    bundle_tarball,
    default_autoinstall_output,
    load_release,
    load_settings,
    provision_module,
    provision_remote,
    remote_shell,
    render_boot_text,
    render_firstboot,
    write_autoinstall,
    write_bundle,
)

ROOT = Path(__file__).resolve().parents[1]
RELEASE = load_release()
PROVISION = provision_module()
POLICY = json.loads((ROOT / "services/ssh/policy.json").read_text())


def completed(stdout="", stderr="", code=0):
    return SimpleNamespace(returncode=code, stdout=stdout, stderr=stderr)


def generate_key(path, key_type):
    subprocess.run(
        ["ssh-keygen", "-q", "-t", key_type, "-N", "", "-f", str(path)],
        check=True, capture_output=True,
    )
    return path.with_suffix(".pub").read_text().strip()


def generate_ed25519(path):
    return generate_key(path, "ed25519")


def secret(path, content):
    path.write_text(content)
    path.chmod(0o600)
    return path


@pytest.fixture
def public_key(tmp_path):
    return generate_ed25519(tmp_path / "admin")


@pytest.fixture
def settings_path(tmp_path, public_key):
    secret(tmp_path / "admin.pub", public_key + "\n")
    secret(tmp_path / "tailscale-authkey", "tskey-auth-testvalue\n")
    secret(tmp_path / "factory-deploy-key", "-----BEGIN OPENSSH PRIVATE KEY-----\nMATERIAL\n-----END OPENSSH PRIVATE KEY-----\n")
    document = tomlkit.document()
    document.update({
        "hostname": "host",
        "admin_user": "dave",
        "admin_keys_file": "admin.pub",
        "disk_serial": "DISKSERIAL1",
        "tailscale_auth_key_file": "tailscale-authkey",
        "factory_url": "https://github.com/dpeckham/factory.git",
        "factory_ref": "main",
        "factory_deploy_key": "factory-deploy-key",
    })
    path = secret(tmp_path / "host.toml", tomlkit.dumps(document))
    return path


def test_release_pin_is_ubuntu_2604_and_matches_mise():
    assert RELEASE["version"] == "26.04"
    assert RELEASE["codename"] == "resolute"
    assert RELEASE["iso"]["sha256"] == "cc8a95cde20f6ced61a322420de00f10cc3c90ced545daa46cb9c1a117f1d927"
    assert "latest" not in json.dumps(RELEASE).lower()
    assert f'opentofu = "{RELEASE["opentofu"]["version"]}"' in (ROOT / "mise.toml").read_text()
    for relative in ("docs/ubuntu.md", "README.md", "docs/ssh.md", "docs/architecture.md", "docs/operations.md"):
        assert f"Ubuntu {RELEASE['version']}" in (ROOT / relative).read_text()
    signatures = set(RELEASE["openssh"]["signatures"])
    policy = [entry["algorithm"] for entry in POLICY["signatures"]]
    assert signatures <= set(policy)
    assert "ssh-ed25519" in signatures
    assert "gap" not in RELEASE["openssh"]
    assert "hostMinimumVersion" not in POLICY
    assert policy == ["ssh-mldsa44-ed25519", "ssh-ed25519"]


def test_release_suites_follow_the_codename():
    mutated = json.loads(json.dumps(RELEASE))
    mutated["codename"] = "other"
    with pytest.raises(PROVISION.ProvisionError, match="codename"):
        PROVISION.validate_release(mutated)


def test_github_known_host_is_the_published_ed25519_key():
    path = ROOT / "services/ubuntu/github_known_hosts"
    lines = [line for line in path.read_text().splitlines() if line and not line.startswith("#")]
    assert lines == [
        "github.com ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"
    ]
    result = subprocess.run(
        ["ssh-keygen", "-lf", str(path)], check=True, capture_output=True, text=True,
    )
    assert "SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU" in result.stdout


def test_example_settings_have_no_secrets_and_parse():
    text = (ROOT / "ubuntu-host.toml.example").read_text()
    parsed = tomlkit.parse(text)
    assert "PRIVATE KEY" not in text and "tskey-" not in text
    assert parsed["disk_serial"] == "REPLACE_WITH_ID_SERIAL"
    assert "factory_deploy_key" in parsed


def test_settings_reject_a_public_file(settings_path):
    settings_path.chmod(0o644)
    with pytest.raises(FleetError, match="0600"):
        load_settings(settings_path)


def test_settings_reject_the_checkout_copy(tmp_path, public_key):
    target = ROOT / "host.toml"
    try:
        target.write_text("hostname = \"host\"\n")
        target.chmod(0o600)
        with pytest.raises(FleetError, match="private/"):
            load_settings(target)
    finally:
        target.unlink(missing_ok=True)


def test_settings_reject_a_symlink(settings_path, tmp_path):
    link = tmp_path / "link.toml"
    link.symlink_to(settings_path)
    with pytest.raises(FleetError, match="symlink"):
        load_settings(link)


def test_settings_require_one_disk_and_one_credential(settings_path):
    raw = tomlkit.parse(settings_path.read_text())
    raw["disk_path"] = "/dev/disk/by-id/nvme-example"
    settings_path.write_text(tomlkit.dumps(raw))
    settings_path.chmod(0o600)
    with pytest.raises(FleetError, match="exactly one of disk_"):
        load_settings(settings_path)


def test_mldsa_key_is_accepted_when_ed25519_can_log_in(settings_path, tmp_path):
    ed25519 = (settings_path.parent / "admin.pub").read_text().strip()
    mldsa = generate_key(tmp_path / "mldsa", "mldsa44-ed25519")
    secret(settings_path.parent / "admin.pub", ed25519 + "\n" + mldsa + "\n")
    loaded = load_settings(settings_path)
    assert [key.split()[0] for key in loaded["admin_keys"]] == ["ssh-ed25519", "ssh-mldsa44-ed25519"]
    output = write_autoinstall(loaded, RELEASE, tmp_path / "media", settings_path=settings_path)
    document = json.loads((output / "user-data").read_text().removeprefix("#cloud-config\n"))
    authorized = document["autoinstall"]["ssh"]["authorized-keys"]
    assert authorized == [ed25519]
    assert "ssh-mldsa44-ed25519" not in "\n".join(authorized)


def test_mldsa_only_settings_need_a_key_this_openssh_implements(settings_path, tmp_path):
    secret(settings_path.parent / "admin.pub", generate_key(tmp_path / "mldsa", "mldsa44-ed25519") + "\n")
    with pytest.raises(FleetError, match="first login"):
        load_settings(settings_path)


def test_malformed_ed25519_key_is_refused(settings_path):
    secret(settings_path.parent / "admin.pub", "ssh-ed25519 AAAA malformed\n")
    with pytest.raises(FleetError, match="ssh-keygen"):
        load_settings(settings_path)


def test_load_settings_keeps_factory_url_configurable(settings_path):
    loaded = load_settings(settings_path)
    assert loaded["factory"]["url"] == "https://github.com/dpeckham/factory.git"
    assert loaded["factory"]["ref"] == "main"
    assert loaded["disk"] == {"serial": "DISKSERIAL1"}
    assert loaded["tailscale_auth_key"] == "tskey-auth-testvalue"
    assert "PRIVATE KEY" in loaded["factory"]["deploy_key"]


def test_autoinstall_contains_the_host_values_and_not_the_deploy_key(settings_path, tmp_path):
    loaded = load_settings(settings_path)
    output = tmp_path / "out"
    write_autoinstall(loaded, RELEASE, output, settings_path=settings_path)
    assert stat.S_IMODE(output.stat().st_mode) == 0o700
    user_data = output / "user-data"
    assert stat.S_IMODE(user_data.stat().st_mode) == 0o600
    text = user_data.read_text()
    assert text.startswith("#cloud-config\n")
    document = json.loads(text.removeprefix("#cloud-config\n"))
    autoinstall = document["autoinstall"]
    assert set(document) == {"autoinstall"}
    assert autoinstall["identity"]["hostname"] == "host"
    assert autoinstall["identity"]["username"] == "dave"
    assert autoinstall["identity"]["password"].startswith("$6$")
    assert autoinstall["ssh"]["allow-pw"] is False
    assert autoinstall["ssh"]["install-server"] is True
    assert autoinstall["ssh"]["authorized-keys"] == loaded["admin_keys"]
    assert autoinstall["storage"]["layout"]["match"] == {"serial": "DISKSERIAL1"}
    assert autoinstall["storage"]["layout"]["name"] == "direct"
    assert "PRIVATE KEY" not in text
    assert "tskey-auth-testvalue" in text
    assert "StrictHostKeyChecking=no" not in text
    assert "ssh-keyscan" not in text
    assert "resolute" in (output / "firstboot.sh").read_text()
    assert RELEASE["iso"]["sha256"] in (output / "BOOT.txt").read_text()
    assert render_boot_text(RELEASE).count(RELEASE["version"]) >= 1


def test_luks_passphrase_stays_out_of_the_provision_bundle(settings_path, tmp_path):
    secret(settings_path.parent / "luks", "correct-horse\n")
    raw = tomlkit.parse(settings_path.read_text())
    raw["luks_passphrase_file"] = "luks"
    settings_path.write_text(tomlkit.dumps(raw))
    settings_path.chmod(0o600)
    loaded = load_settings(settings_path)
    output = write_autoinstall(loaded, RELEASE, tmp_path / "media", settings_path=settings_path)
    document = json.loads((output / "user-data").read_text().removeprefix("#cloud-config\n"))
    layout = document["autoinstall"]["storage"]["layout"]
    assert layout["name"] == "lvm"
    assert layout["password"] == "correct-horse"
    bundle = write_bundle(tmp_path / "bundle", loaded)
    bundled = json.loads((bundle / "settings.json").read_text())
    assert "luks_passphrase" not in bundled
    assert "correct-horse" not in (bundle / "settings.json").read_text()
    assert stat.S_IMODE((bundle / "settings.json").stat().st_mode) == 0o600


def test_console_password_is_hashed_and_not_copied(settings_path, tmp_path):
    secret(settings_path.parent / "console", "console-secret\n")
    raw = tomlkit.parse(settings_path.read_text())
    raw["console_password_file"] = "console"
    settings_path.write_text(tomlkit.dumps(raw))
    settings_path.chmod(0o600)
    loaded = load_settings(settings_path)
    output = write_autoinstall(loaded, RELEASE, tmp_path / "media", settings_path=settings_path)
    text = (output / "user-data").read_text()
    assert "console-secret" not in text
    document = json.loads(text.removeprefix("#cloud-config\n"))
    assert document["autoinstall"]["identity"]["password"].startswith("$6$")


def test_autoinstall_refuses_the_checkout(settings_path):
    loaded = load_settings(settings_path)
    with pytest.raises(FleetError, match="private/"):
        write_autoinstall(loaded, RELEASE, ROOT / "autoinstall-out", settings_path=settings_path)
    assert not (ROOT / "autoinstall-out").exists()


def test_default_output_is_beside_the_settings(settings_path):
    loaded = load_settings(settings_path)
    assert default_autoinstall_output(settings_path, loaded) == settings_path.parent / "host" / "autoinstall"


def test_firstboot_script_passes_bash_and_shellcheck(settings_path):
    script = render_firstboot(load_settings(settings_path), RELEASE)
    path = settings_path.parent / "firstboot.sh"
    path.write_text(script)
    subprocess.run(["bash", "-n", str(path)], check=True)
    shellcheck = shutil.which("shellcheck")
    if shellcheck is None:
        pytest.fail("shellcheck is not installed; mise run test provides it")
    subprocess.run([shellcheck, "-s", "bash", str(path)], check=True)
    assert "tskey-" not in script
    assert "StrictHostKeyChecking=no" not in script
    assert RELEASE["tailscale"]["fingerprint"] in script


def test_seed_iso_invokes_xorriso(settings_path, tmp_path, monkeypatch):
    from fleet.ubuntu import build_seed_iso

    loaded = load_settings(settings_path)
    output = write_autoinstall(loaded, RELEASE, tmp_path / "media", settings_path=settings_path)
    calls = []

    def fake_run(command, check):
        calls.append(command)
        Path(command[command.index("-output") + 1]).write_bytes(b"iso")

    monkeypatch.setattr("fleet.ubuntu.subprocess.run", fake_run)
    build_seed_iso(output)
    assert calls and calls[0][0] == "xorriso" and "CIDATA" in calls[0]
    assert (output / "seed.iso").is_file()


def test_remote_bundle_has_no_path_escape(settings_path, tmp_path):
    loaded = load_settings(settings_path)
    bundle = write_bundle(tmp_path / "bundle", loaded)
    payload = bundle_tarball(bundle)
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as archive:
        names = archive.getnames()
    assert names
    assert all(name.startswith("provision-bundle/") and ".." not in name.split("/") for name in names)
    script = remote_shell(bundle)
    assert "StrictHostKeyChecking=no" not in script
    assert "ssh-keyscan" not in script


def test_provision_plan_does_not_apply_tofu():
    text = "\n".join(PROVISION.PLAN)
    assert "docker-sbx" in text
    assert "Do not plan or apply" in text
    assert "Do not create pools" in text
    source = (ROOT / "scripts/ubuntu_provision.py").read_text() + (ROOT / "src/fleet/ubuntu.py").read_text()
    for banned in (
        "StrictHostKeyChecking=no", "StrictHostKeyChecking=accept-new",
        "UserKnownHostsFile=/dev/null", "ssh-keyscan", "get.docker.com",
        "incus admin init", "curl | sh",
    ):
        assert banned not in source


def test_algorithm_intersection_stays_inside_the_policy():
    with pytest.raises(PROVISION.ProvisionError, match="SSH policy"):
        PROVISION.intersect_algorithms(POLICY, {"curve25519-sha256"}, {"ssh-ed25519"})
    signatures, kex = PROVISION.intersect_algorithms(
        POLICY,
        {"curve25519-sha256", *POLICY["kexAlgorithms"]},
        {"ssh-ed25519", "ssh-rsa"},
    )
    assert signatures == ["ssh-ed25519"]
    assert "curve25519-sha256" not in kex
    assert "ssh-rsa" not in signatures
    assert kex[0] == POLICY["kexAlgorithms"][0]
    both, hybrid = PROVISION.intersect_algorithms(
        POLICY,
        set(POLICY["kexAlgorithms"]),
        {"ssh-ed25519", "ssh-mldsa44-ed25519", "ssh-rsa"},
    )
    assert both == ["ssh-mldsa44-ed25519", "ssh-ed25519"]
    assert hybrid == POLICY["kexAlgorithms"]


def test_sshd_config_matches_the_intersection(tmp_path):
    config = PROVISION.render_sshd_config(
        user="dave", signatures=["ssh-ed25519"],
        kex=["sntrup761x25519-sha512@openssh.com"],
        host_key_paths=[tmp_path / "ssh_host_ed25519_key"],
        authorized_keys_dir=tmp_path / "keys",
    )
    assert "PasswordAuthentication no" in config
    assert "PermitRootLogin no" in config
    assert "KbdInteractiveAuthentication no" in config
    assert "AuthenticationMethods publickey" in config
    assert "AllowUsers dave" in config
    assert "ssh-rsa" not in config
    assert "curve25519" not in config
    assert "ssh-mldsa44-ed25519" not in config
    nft = PROVISION.render_nft("tailscale0")
    assert "tcp dport 22 drop" in nft
    assert 'iifname "tailscale0" tcp dport 22 accept' in nft
    assert "flush ruleset" not in nft


def test_factory_git_command_pins_github_and_hides_the_token(tmp_path):
    known = ROOT / "services/ubuntu/github_known_hosts"
    command = PROVISION.git_ssh_command(tmp_path / "key", known)
    assert "StrictHostKeyChecking=yes" in command
    assert "IdentitiesOnly=yes" in command
    assert "IdentityAgent=none" in command
    assert "HostKeyAlgorithms=ssh-ed25519" in command
    assert "StrictHostKeyChecking=no" not in command
    assert "ssh-keyscan" not in command
    paths = PROVISION.Paths(state=tmp_path / "state")
    factory = {
        "url": "https://github.com/dpeckham/factory.git",
        "ref": "v1",
        "deploy_key": None,
        "token": "github_pat_example",
    }
    env = PROVISION.factory_git_env(factory, paths, known)
    helper = (paths.private / "factory-credential-helper").read_text()
    assert "github_pat_example" not in helper
    assert "github_pat_example" in (paths.private / "factory-token").read_text()
    assert "GIT_SSH_COMMAND" not in env
    assert PROVISION.factory_fetch_url(factory) == "https://github.com/dpeckham/factory.git"
    deploy = dict(factory, deploy_key="-----BEGIN OPENSSH PRIVATE KEY-----\nX\n", token=None)
    assert PROVISION.factory_fetch_url(deploy) == "git@github.com:dpeckham/factory.git"


def test_opentofu_checksum_mismatch_stops(tmp_path, monkeypatch):
    calls = []

    def fake_run(command, **kwargs):
        calls.append(command)
        if command[0] == "tofu":
            return completed(code=1)
        if command[0] == "curl":
            Path(command[command.index("--output") + 1]).write_bytes(b"not-the-package")
            return completed()
        return completed()

    monkeypatch.setattr(PROVISION, "run", fake_run)
    release = json.loads(json.dumps(RELEASE))
    release["opentofu"]["sha256"] = "0" * 64
    with pytest.raises(PROVISION.ProvisionError, match="checksum"):
        PROVISION.ensure_opentofu(release, PROVISION.Paths(state=tmp_path / "state"))
    assert not any(command[0] == "dpkg" for command in calls)


def test_provision_converges_without_preseed_or_secret_arguments(settings_path, tmp_path, monkeypatch):
    loaded = load_settings(settings_path)
    paths = PROVISION.Paths(
        state=tmp_path / "state",
        ssh_dir=tmp_path / "ssh",
        sudoers=tmp_path / "sudoers.d" / "fleet-admin",
        nft=tmp_path / "nft" / "ssh.nft",
        unit_dir=tmp_path / "systemd",
        apt_keyrings=tmp_path / "keyrings",
        share_keyrings=tmp_path / "share-keyrings",
        apt_sources=tmp_path / "sources",
    )
    factory = paths.factory
    (factory / "scripts").mkdir(parents=True)
    (factory / ".git").mkdir()
    (factory / "scripts" / "install.sh").write_text("#!/bin/bash\nexit 0\n")
    kvm = tmp_path / "kvm"
    kvm.write_text("")
    calls = []
    state = {"tailscale": False}

    def fake_run(command, **kwargs):
        calls.append((list(command), kwargs))
        if command[0] == "curl":
            Path(command[command.index("--output") + 1]).write_bytes(b"key-material")
        if command[0] == "gpg":
            fingerprint = RELEASE["docker"]["fingerprint"] if "docker" in command[-1] else RELEASE["tailscale"]["fingerprint"]
            return completed(f"fpr:::::::::{fingerprint}:\n")
        if command[:3] == ["ssh", "-Q", "kex"]:
            return completed("curve25519-sha256\n" + "\n".join(POLICY["kexAlgorithms"]) + "\n")
        if command[:3] == ["ssh", "-Q", "key"]:
            return completed("ssh-ed25519\nssh-rsa\n")
        if command[:2] == ["/usr/sbin/sshd", "-V"]:
            return completed(stderr="OpenSSH_10.2p1 Ubuntu\n")
        if command[0] == "ssh-keygen" and "-f" in command:
            Path(command[command.index("-f") + 1]).write_text("key")
        if command[0] == "tailscale" and command[1] == "status":
            backend = "Running" if state["tailscale"] else "Stopped"
            return completed(json.dumps({"BackendState": backend}))
        if command[0] == "tailscale" and command[1] == "up":
            assert loaded["tailscale_auth_key"] not in command
            assert kwargs["env"]["TS_AUTHKEY"] == loaded["tailscale_auth_key"]
            state["tailscale"] = True
        if command[0] == "tofu":
            return completed(f"OpenTofu v{RELEASE['opentofu']['version']}\n")
        if command[:2] == ["dpkg", "--print-architecture"]:
            return completed("amd64\n")
        if command[:2] == ["apt-cache", "policy"]:
            return completed("Candidate: 1.0\n")
        if command[0] == "git" and "status" in command:
            return completed("")
        if command[0] == "bash" and str(command[-1]).endswith("install.sh"):
            assert "TS_AUTHKEY" not in kwargs.get("env", {})
            assert loaded["factory"]["deploy_key"] not in " ".join(kwargs.get("env", {}))
        return completed()

    monkeypatch.setattr(PROVISION, "run", fake_run)
    os_release = 'ID=ubuntu\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\n'
    PROVISION.provision(
        loaded, RELEASE, POLICY, ROOT / "services/ubuntu/github_known_hosts",
        paths=paths, machine="x86_64", os_release=os_release, kvm_device=kvm,
    )
    commands = [command for command, _kwargs in calls]
    joined = [" ".join(command) for command in commands]
    assert not any("incus admin" in item or "preseed" in item for item in joined)
    assert ["usermod", "-aG", "kvm", "dave"] in commands
    assert any(command[0] == "apt-get" and "docker-sbx" in command and "tailscale" in command for command in commands)
    assert any(command[0] == "apt-get" and "incus" in command and "qemu-kvm" not in command for command in commands)
    up = [command for command in commands if command[:2] == ["tailscale", "up"]]
    assert up and "--ssh=false" in up[0]
    install = max(index for index, command in enumerate(commands) if command[0] == "bash")
    firewall = min(index for index, command in enumerate(commands) if command[0].endswith("nft") or "fleet-ssh-firewall.service" in command)
    assert firewall > install
    config = paths.sshd_config.read_text()
    assert "PasswordAuthentication no" in config
    assert "PermitRootLogin no" in config
    assert "ssh-rsa" not in config
    assert "curve25519" not in config
    assert "ssh-ed25519" in config
    assert (paths.private / "factory-deploy-key").stat().st_mode & 0o777 == 0o600
    nft = paths.nft.read_text()
    assert "flush ruleset" not in nft
    keygens = [command for command in commands if command[:2] == ["ssh-keygen", "-q"]]
    PROVISION.provision(
        loaded, RELEASE, POLICY, ROOT / "services/ubuntu/github_known_hosts",
        paths=paths, machine="x86_64", os_release=os_release, kvm_device=kvm,
    )
    later = [command for command, _kwargs in calls if command[:2] == ["ssh-keygen", "-q"]]
    assert len(later) == len(keygens)


def test_existing_inventory_defaults_and_ubuntu_is_opt_in(tmp_path):
    path = tmp_path / "fleet.toml"
    path.write_text('[host.linux]\nbackend = "incus"\naddress = "h"\nuser = "operator"\n')
    path.chmod(0o600)
    assert Inventory(path).host("linux").os == "nixos"
    assert OS_BY_BACKEND["incus"][0] == "nixos"
    with pytest.raises(FleetError, match="lima"):
        Host("mac", "lima", os="ubuntu")
    inventory = Inventory(path)
    inventory.set_host(Host("server", "incus", "host.example", "dave", os="ubuntu"))
    with pytest.raises(FleetError, match="OpenTofu"):
        inventory.set_vm(VM("side", "server"))


def test_cli_registers_ubuntu_and_dry_run_prints_no_secrets(settings_path, monkeypatch):
    config = settings_path.parent / "fleet.toml"
    monkeypatch.setenv("FLEET_CONFIG", str(config))
    added = CliRunner().invoke(cli, [
        "host", "add", "server", "--backend", "incus", "--os", "ubuntu",
        "--ssh", "dave@host.example",
    ])
    assert added.exit_code == 0, added.output
    assert Inventory(config).host("server").os == "ubuntu"
    rejected = CliRunner().invoke(cli, ["host", "add", "mac", "--backend", "lima", "--os", "ubuntu"])
    assert rejected.exit_code != 0
    monkeypatch.setattr("fleet.runner.run", lambda *args, **kwargs: pytest.fail("contacted a host"))
    dry = CliRunner().invoke(cli, ["ubuntu", "provision", "--settings", str(settings_path), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "docker-sbx" in dry.output
    assert "No host was contacted." in dry.output
    assert "tskey-auth-testvalue" not in dry.output
    assert "PRIVATE KEY" not in dry.output


def test_cli_provision_ships_the_bundle_on_stdin_not_in_argv(settings_path, monkeypatch):
    config = settings_path.parent / "fleet.toml"
    monkeypatch.setenv("FLEET_CONFIG", str(config))
    Inventory(config).set_host(Host("server", "incus", "host.example", "dave", os="ubuntu"))
    captured = {}

    def fake_run(host, command, **kwargs):
        captured["host"] = host.name
        captured["command"] = command
        captured["stdin"] = kwargs.get("stdin", "")

    monkeypatch.setattr("fleet.runner.run", fake_run)
    result = CliRunner().invoke(cli, [
        "ubuntu", "provision", "--settings", str(settings_path), "--host", "server",
    ])
    assert result.exit_code == 0, result.output
    assert captured["command"] == ["sudo", "-n", "bash", "-s", "--"]
    assert "tskey-auth-testvalue" not in " ".join(captured["command"])
    assert "PRIVATE KEY" not in " ".join(captured["command"])
    assert "END_BUNDLE" in captured["stdin"]
    assert "StrictHostKeyChecking=no" not in captured["stdin"]
    Inventory(config).set_host(Host("old", "incus", "host.example", "dave"))
    rejected = CliRunner().invoke(cli, [
        "ubuntu", "provision", "--settings", str(settings_path), "--host", "old",
    ])
    assert rejected.exit_code != 0


def test_wrong_os_is_not_provisioned(tmp_path, monkeypatch):
    text = 'ID=nixos\nVERSION_ID="26.05"\nVERSION_CODENAME=nixos\n'
    with pytest.raises(PROVISION.ProvisionError, match="NixOS"):
        PROVISION.check_platform("x86_64", text, RELEASE, tmp_path / "kvm")


# ---- provisioning again, after the Tailscale auth key was deleted ----------------------------

def without_key_setting(settings_path):
    document = tomlkit.parse(settings_path.read_text())
    del document["tailscale_auth_key_file"]
    secret(settings_path, tomlkit.dumps(document))


def test_provisioning_again_does_not_need_the_deleted_tailscale_key(settings_path):
    """The runbook has the key deleted after the install. Provisioning again must still load."""
    (settings_path.parent / "tailscale-authkey").unlink()
    assert load_settings(settings_path, tailscale_key_required=False)["tailscale_auth_key"] is None
    without_key_setting(settings_path)
    assert load_settings(settings_path, tailscale_key_required=False)["tailscale_auth_key"] is None


def test_install_media_still_requires_the_tailscale_key(settings_path, tmp_path):
    key = settings_path.parent / "tailscale-authkey"
    key.unlink()
    with pytest.raises(FleetError, match="tailscale_auth_key_file"):
        load_settings(settings_path)
    without_key_setting(settings_path)
    with pytest.raises(FleetError, match="settings must set tailscale_auth_key_file"):
        load_settings(settings_path)
    loaded = load_settings(settings_path, tailscale_key_required=False)
    with pytest.raises(FleetError, match="install media needs the Tailscale auth key"):
        write_autoinstall(loaded, RELEASE, tmp_path / "out")


def test_a_key_that_is_present_is_still_read_and_checked_when_provisioning(settings_path):
    assert load_settings(settings_path, tailscale_key_required=False)["tailscale_auth_key"] == "tskey-auth-testvalue"
    secret(settings_path.parent / "tailscale-authkey", "not-a-tailscale-key\n")
    with pytest.raises(FleetError, match="single tskey- line"):
        load_settings(settings_path, tailscale_key_required=False)
    # A key file that others can read is refused, not skipped.
    secret(settings_path.parent / "tailscale-authkey", "tskey-auth-testvalue\n").chmod(0o644)
    with pytest.raises(FleetError, match="0600"):
        load_settings(settings_path, tailscale_key_required=False)


def test_an_enrolled_host_is_left_alone_and_an_unenrolled_one_without_a_key_stops(monkeypatch):
    commands = []
    monkeypatch.setattr(PROVISION, "run", lambda command, **options: commands.append(command))
    monkeypatch.setattr(PROVISION, "tailscale_backend", lambda: "Running")
    PROVISION.ensure_tailscale_up({"hostname": "host", "tailscale_auth_key": None})
    assert commands == []
    monkeypatch.setattr(PROVISION, "tailscale_backend", lambda: "NeedsLogin")
    with pytest.raises(PROVISION.ProvisionError, match="not connected and the settings carry no auth key"):
        PROVISION.ensure_tailscale_up({"hostname": "host", "tailscale_auth_key": None})
    assert commands == []


def test_cli_provision_dry_run_and_bundle_work_without_the_key(settings_path, monkeypatch, tmp_path):
    (settings_path.parent / "tailscale-authkey").unlink()
    monkeypatch.setattr("fleet.runner.run", lambda *args, **kwargs: pytest.fail("contacted a host"))
    dry = CliRunner().invoke(cli, ["ubuntu", "provision", "--settings", str(settings_path), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    bundle = tmp_path / "bundle"
    written = CliRunner().invoke(cli, ["ubuntu", "provision", "--settings", str(settings_path), "--bundle", str(bundle)])
    assert written.exit_code == 0, written.output
    shipped = json.loads((bundle / "settings.json").read_text())
    assert shipped["tailscale_auth_key"] is None
    PROVISION.validate_normalized(shipped, POLICY)
    media = CliRunner().invoke(cli, ["ubuntu", "autoinstall", "--settings", str(settings_path)])
    assert media.exit_code != 0 and "tailscale_auth_key_file" in media.output


FACTORY_CONFIG = {
    "apps": {
        "coder": {"client_id": "Iv23liPMQmj4HQkEdzSm", "private_key": "/etc/factory/github-app-coder.pem"},
        "reviewer": {"client_id": "Iv23li5EfvA6IRJBPnel", "private_key": "/etc/factory/github-app-reviewer.pem"},
    },
    "projects": ["dpeckham/factory-pilot", "dpeckham/minibooks"],
}
FACTORY_CONFIG_TEXT = """[apps.coder]
client_id = "Iv23liPMQmj4HQkEdzSm"
private_key = "/etc/factory/github-app-coder.pem"

[apps.reviewer]
client_id = "Iv23li5EfvA6IRJBPnel"
private_key = "/etc/factory/github-app-reviewer.pem"

[[project]]
repo = "dpeckham/factory-pilot"

[[project]]
repo = "dpeckham/minibooks"
"""


def with_factory_config(settings_path, projects=None, apps=None):
    document = tomlkit.parse(settings_path.read_text())
    document["factory_projects"] = FACTORY_CONFIG["projects"] if projects is None else projects
    if apps is None:
        apps = tomlkit.table()
        for role, values in FACTORY_CONFIG["apps"].items():
            entry = tomlkit.table()
            entry.update(values)
            apps[role] = entry
    document["factory_apps"] = apps
    settings_path.write_text(tomlkit.dumps(document))
    settings_path.chmod(0o600)
    return settings_path


def factory_paths(tmp_path):
    import grp
    import os
    group = grp.getgrgid(os.getgid()).gr_name
    return PROVISION.Paths(factory_config=tmp_path / "etc" / "factory.toml", factory_group=group)


def test_factory_config_renders_the_factory_format():
    import tomllib
    text = PROVISION.render_factory_config(FACTORY_CONFIG)
    assert text == FACTORY_CONFIG_TEXT
    parsed = tomllib.loads(text)
    assert [entry["repo"] for entry in parsed["project"]] == FACTORY_CONFIG["projects"]
    assert parsed["apps"]["reviewer"]["private_key"] == "/etc/factory/github-app-reviewer.pem"


def test_settings_carry_the_factory_config_and_reject_half_of_it(settings_path):
    assert "factory_config" not in load_settings(settings_path)
    with_factory_config(settings_path)
    assert load_settings(settings_path)["factory_config"] == FACTORY_CONFIG
    document = tomlkit.parse(settings_path.read_text())
    del document["factory_apps"]
    settings_path.write_text(tomlkit.dumps(document))
    with pytest.raises(FleetError, match="both factory_projects and factory_apps"):
        load_settings(settings_path)


@pytest.mark.parametrize("projects", [["not-a-repo"], ["owner/repo", "owner/repo"], ["owner/repo.git"], "owner/repo"])
def test_settings_reject_bad_factory_projects(settings_path, projects):
    with_factory_config(settings_path, projects=projects)
    with pytest.raises(FleetError):
        load_settings(settings_path)


def test_settings_reject_a_relative_app_key_path(settings_path):
    apps = {"coder": {"client_id": "Iv23a", "private_key": "coder.pem"},
            "reviewer": {"client_id": "Iv23b", "private_key": "/etc/factory/github-app-reviewer.pem"}}
    with_factory_config(settings_path, apps=apps)
    with pytest.raises(FleetError, match="absolute path"):
        load_settings(settings_path)


def test_factory_config_is_written_atomically_with_mode_0640_and_is_idempotent(tmp_path, monkeypatch):
    import os
    paths = factory_paths(tmp_path)
    monkeypatch.setattr(PROVISION.os, "chown", lambda *args: None)
    settings = {"factory_config": FACTORY_CONFIG}
    assert PROVISION.install_factory_config(settings, paths) is True
    target = paths.factory_config
    assert target.read_text() == FACTORY_CONFIG_TEXT
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    before = target.stat().st_ino
    assert PROVISION.install_factory_config(settings, paths) is True
    assert target.stat().st_ino == before
    target.write_text("# edited by hand\n")
    PROVISION.install_factory_config(settings, paths)
    assert target.read_text() == FACTORY_CONFIG_TEXT
    assert sorted(p.name for p in target.parent.iterdir()) == ["factory.toml"]
    assert os.getuid() == target.stat().st_uid


def test_factory_config_absent_leaves_an_existing_file_alone(tmp_path):
    paths = factory_paths(tmp_path)
    paths.factory_config.parent.mkdir(parents=True)
    paths.factory_config.write_text("# written by hand\n")
    assert PROVISION.install_factory_config({}, paths) is False
    assert PROVISION.install_factory_config({"factory_config": None}, paths) is False
    assert paths.factory_config.read_text() == "# written by hand\n"


def test_render_factory_config_flag_prints_and_writes_nothing(settings_path, tmp_path):
    import sys
    with_factory_config(settings_path)
    bundle = tmp_path / "bundle"
    write_bundle(bundle, load_settings(settings_path))
    script = ROOT / "scripts" / "ubuntu_provision.py"
    result = subprocess.run(
        [sys.executable, str(script), "--settings", str(bundle / "settings.json"), "--render-factory-config"],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == FACTORY_CONFIG_TEXT
    cli_result = CliRunner().invoke(cli, ["ubuntu", "factory-config", "--settings", str(settings_path)])
    assert cli_result.exit_code == 0, cli_result.output
    assert cli_result.output == FACTORY_CONFIG_TEXT
