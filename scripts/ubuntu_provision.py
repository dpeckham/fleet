#!/usr/bin/env python3
"""Idempotent provisioning for an installed Ubuntu host.

Does not install an OS, partition disks, or create Incus resources. OpenTofu
remains the only owner of Incus pools, networks, projects, and instances.
Re-running converges packages, SSH policy, Tailscale, and the factory checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import grp
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

PLAN = (
    "Check that this is the pinned Ubuntu release and that /dev/kvm exists.",
    "Install KVM and put the administrator in the kvm group.",
    "Install Incus from Ubuntu and start it. Do not create pools, networks, projects, or instances.",
    "Install docker-sbx from Docker's apt repository for this Ubuntu codename.",
    "Install Tailscale from Tailscale's apt repository and enroll the host if it is not already up.",
    "Install the pinned OpenTofu package. Do not plan or apply.",
    "Configure OpenSSH to the intersection of services/ssh/policy.json and this sshd.",
    "Clone or update the factory checkout and run scripts/install.sh.",
    "Render /etc/factory/factory.toml from the private factory settings, when they are set.",
    "Drop new SSH connections that are not on the management interface.",
)

APT_SPEC = re.compile(r"^[a-z0-9][a-z0-9+.-]*(?:=[A-Za-z0-9.+:~_-]+)?$")
HOSTNAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
USER_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
DISK_VALUE_RE = re.compile(r"^[A-Za-z0-9_./:+-]{1,256}$")
FACTORY_URL_RE = re.compile(
    r"^(?:https://github.com/|git@github.com:)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?$"
)
FACTORY_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}")
FACTORY_ROLES = ("coder", "reviewer")
FACTORY_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
FACTORY_KEY_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]{1,255}")
INTERFACE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_.:-]{0,14}$")
MANAGED_SSHD = "# fleet-managed sshd configuration"
SECRET_ENV = (
    "TS_AUTHKEY", "GIT_SSH_COMMAND", "GIT_CONFIG_COUNT",
    "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0",
)


class ProvisionError(Exception):
    """A host-provisioning failure that should stop the run."""


@dataclass
class Paths:
    state: Path = Path("/var/lib/fleet")
    ssh_dir: Path = Path("/etc/ssh")
    sudoers: Path = Path("/etc/sudoers.d/fleet-admin")
    nft: Path = Path("/etc/fleet/ssh-firewall.nft")
    unit_dir: Path = Path("/etc/systemd/system")
    apt_keyrings: Path = Path("/etc/apt/keyrings")
    share_keyrings: Path = Path("/usr/share/keyrings")
    apt_sources: Path = Path("/etc/apt/sources.list.d")
    factory_config: Path = Path("/etc/factory/factory.toml")
    factory_group: str = "factory"

    @property
    def private(self):
        return self.state / "private"

    @property
    def factory(self):
        return self.state / "factory"

    @property
    def cache(self):
        return self.state / "cache"

    @property
    def sshd_config(self):
        return self.ssh_dir / "sshd_config"

    @property
    def authorized_keys_dir(self):
        return self.ssh_dir / "fleet-authorized-keys"

    @property
    def firewall_unit(self):
        return self.unit_dir / "fleet-ssh-firewall.service"


def run(command, *, capture=False, env=None, cwd=None, allowed=(0,)):
    try:
        result = subprocess.run(
            [str(arg) for arg in command],
            check=False, text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            env=env, cwd=cwd,
        )
    except OSError as error:
        raise ProvisionError(f"cannot execute {command[0]}: {error.strerror}") from error
    if result.returncode not in allowed:
        detail = ""
        if capture and result.stderr:
            detail = ": " + result.stderr.strip().splitlines()[-1][:300]
        raise ProvisionError(f"{command[0]} failed (exit {result.returncode}){detail}")
    return result


def command_output(command):
    result = run(command, capture=True, allowed=(0, 1))
    return result.returncode, result.stdout


def base_env():
    env = os.environ.copy()
    for name in SECRET_ENV:
        env.pop(name, None)
    return env


def write_text(path, content, mode):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    os.chmod(path, mode)


def ensure_dir(path, mode):
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def parse_os_release(text):
    values = {}
    for line in text.splitlines():
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value.strip().strip('"').strip("'")
    return values


def check_platform(machine, os_release, release, kvm_device):
    if machine not in release["architectures"]:
        names = ", ".join(release["architectures"])
        raise ProvisionError(f"this Ubuntu path is pinned for {names}; this machine is {machine}")
    values = parse_os_release(os_release)
    if values.get("ID") != "ubuntu":
        raise ProvisionError("this provisioner is for Ubuntu; the NixOS host still uses the bootstrap app")
    if values.get("VERSION_ID") != release["version"] or values.get("VERSION_CODENAME") != release["codename"]:
        found = values.get("PRETTY_NAME", "an unexpected OS")
        raise ProvisionError(
            f"this host is {found}; release.json pins Ubuntu {release['version']} ({release['codename']})"
        )
    if not Path(kvm_device).exists():
        raise ProvisionError(
            f"{kvm_device} is missing. Enable SVM or VT-x in firmware and reboot before provisioning."
        )


def ensure_kvm_device(path):
    if path.exists():
        return
    for module in ("kvm_amd", "kvm_intel", "kvm"):
        try:
            run(["modprobe", module], allowed=(0, 1))
        except ProvisionError:
            continue
    if not path.exists():
        raise ProvisionError(
            f"{path} is missing. Enable SVM or VT-x in firmware and reboot before provisioning."
        )


def _https(url, label):
    if not isinstance(url, str) or not url.startswith("https://") or any(character.isspace() for character in url):
        raise ProvisionError(f"{label} must be an https URL")


def _apt_spec(value, label):
    if not isinstance(value, str) or not APT_SPEC.fullmatch(value):
        raise ProvisionError(f"{label} is not an apt package spec")


def validate_release(release):
    required = (
        "version", "codename", "architectures", "dpkgArchitecture", "iso", "openssh",
        "packages", "opentofu", "docker", "tailscale",
    )
    if not isinstance(release, dict) or any(key not in release for key in required):
        raise ProvisionError("release.json is missing a required field")
    if not re.fullmatch(r"\d+\.\d+", release["version"]):
        raise ProvisionError("release version must look like 26.04")
    if not re.fullmatch(r"[a-z]+", release["codename"]):
        raise ProvisionError("release codename must be one lowercase word")
    architectures = release["architectures"]
    if (
        not isinstance(architectures, list) or not architectures
        or any(not isinstance(item, str) or not re.fullmatch(r"[A-Za-z0-9_]+", item) for item in architectures)
        or not re.fullmatch(r"[a-z0-9]+", release["dpkgArchitecture"])
    ):
        raise ProvisionError("release architectures are invalid")
    iso = release["iso"]
    for key in ("name", "url", "sha256"):
        if key not in iso:
            raise ProvisionError("release iso is incomplete")
    _https(iso["url"], "iso url")
    if not re.fullmatch(r"[0-9a-f]{64}", iso["sha256"]):
        raise ProvisionError("iso sha256 must be 64 hex characters")
    if release["version"] not in iso["name"] or release["version"] not in iso["url"]:
        raise ProvisionError("ISO name and URL must include the Ubuntu version")
    openssh = release["openssh"]
    if not re.fullmatch(r"\d+\.\d+p\d+", openssh.get("version", "")):
        raise ProvisionError("openssh version must look like 10.2p1")
    if not openssh.get("signatures"):
        raise ProvisionError("openssh signatures must list at least ssh-ed25519")
    packages = release["packages"]
    for name in packages.get("base", []) + packages.get("kvm", []):
        _apt_spec(name, "package")
    for key in ("incus", "sandboxes", "tailscale"):
        _apt_spec(packages.get(key, ""), key)
    tofu = release["opentofu"]
    for key in ("version", "filename", "url", "sha256"):
        if key not in tofu:
            raise ProvisionError("opentofu pin is incomplete")
    _https(tofu["url"], "opentofu url")
    if not re.fullmatch(r"[0-9a-f]{64}", tofu["sha256"]):
        raise ProvisionError("opentofu sha256 must be 64 hex characters")
    if tofu["version"] not in tofu["url"] or tofu["version"] not in tofu["filename"]:
        raise ProvisionError("OpenTofu URL and filename must include the pinned version")
    for vendor in ("docker", "tailscale"):
        block = release[vendor]
        for key in ("keyUrl", "fingerprint", "repo", "suite", "component"):
            if key not in block:
                raise ProvisionError(f"{vendor} repository pin is incomplete")
        _https(block["keyUrl"], f"{vendor} key url")
        _https(block["repo"], f"{vendor} repo")
        if not re.fullmatch(r"[0-9A-F]{40}", block["fingerprint"]):
            raise ProvisionError(f"{vendor} fingerprint must be 40 hex characters")
        if block["suite"] != release["codename"]:
            raise ProvisionError(f"{vendor} suite must match the Ubuntu codename")
    if not release["tailscale"]["keyUrl"].endswith(f"/{release['codename']}.noarmor.gpg"):
        raise ProvisionError("tailscale key URL must use the Ubuntu codename")
    if "latest" in json.dumps(release).lower():
        raise ProvisionError("release.json must not use a latest channel")
    if "ssh-ed25519" not in openssh["signatures"]:
        raise ProvisionError("openssh signatures must include ssh-ed25519")
    if any(not isinstance(name, str) or not name.startswith("ssh-") for name in openssh["signatures"]):
        raise ProvisionError("openssh signatures must be SSH public-key algorithms")
    return release


def resolve_support_file(bundled_name, repo_parts):
    bundled = Path(__file__).resolve().parent / bundled_name
    if bundled.is_file():
        return bundled
    return Path(__file__).resolve().parents[1].joinpath(*repo_parts)


def load_release(path=None):
    path = Path(path) if path else resolve_support_file("release.json", ("services", "ubuntu", "release.json"))
    try:
        release = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise ProvisionError(f"cannot read {path}") from error
    return validate_release(release)


def load_policy(path=None):
    path = Path(path) if path else resolve_support_file("policy.json", ("services", "ssh", "policy.json"))
    try:
        policy = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise ProvisionError(f"cannot read {path}") from error
    if not policy.get("signatures") or not policy.get("kexAlgorithms"):
        raise ProvisionError("SSH policy is incomplete")
    return policy


def fingerprints_from_colons(text):
    found = []
    for line in text.splitlines():
        parts = line.split(":")
        if parts and parts[0] == "fpr" and len(parts) > 9 and parts[9]:
            found.append(parts[9].upper())
    return found


def assert_fingerprint(text, expected):
    if expected.upper() not in fingerprints_from_colons(text):
        raise ProvisionError("signing key fingerprint does not match release.json")


def install_signing_key(url, dest, fingerprint):
    _https(url, "signing key")
    dest.parent.mkdir(parents=True, exist_ok=True)
    temporary = dest.with_name(dest.name + ".download")
    try:
        run(["curl", "-fsSL", "--retry", "3", "--output", str(temporary), url])
        result = run(
            ["gpg", "--batch", "--show-keys", "--with-colons", str(temporary)],
            capture=True,
        )
        assert_fingerprint(result.stdout, fingerprint)
        os.chmod(temporary, 0o644)
        os.replace(temporary, dest)
    finally:
        temporary.unlink(missing_ok=True)
    os.chmod(dest, 0o644)


def render_deb822(*, uri, suite, component, signed_by, arch):
    lines = [
        "Types: deb",
        f"URIs: {uri}",
        f"Suites: {suite}",
        f"Components: {component}",
        f"Architectures: {arch}",
        f"Signed-By: {signed_by}",
    ]
    return "\n".join(lines) + "\n"


def apt_env():
    env = base_env()
    env["DEBIAN_FRONTEND"] = "noninteractive"
    return env


def apt_update():
    run(["apt-get", "update"], env=apt_env())


def apt_install(packages):
    if not packages:
        return
    run([
        "apt-get", "install", "-y",
        "-o", "Dpkg::Options::=--force-confdef",
        "-o", "Dpkg::Options::=--force-confold",
        *packages,
    ], env=apt_env())


def package_available(name):
    code, output = command_output(["apt-cache", "policy", name])
    if code != 0:
        return False
    for line in output.splitlines():
        stripped = line.strip()
        if stripped.startswith("Candidate:"):
            return stripped != "Candidate: (none)"
    return False


def check_dpkg_arch(release):
    code, output = command_output(["dpkg", "--print-architecture"])
    arch = output.strip()
    if code != 0 or arch != release["dpkgArchitecture"]:
        raise ProvisionError(
            f"dpkg architecture is {arch or 'unknown'}; release.json pins {release['dpkgArchitecture']}"
        )
    return arch


def enable_if_present(unit):
    code, _output = command_output(["systemctl", "cat", unit])
    if code == 0:
        run(["systemctl", "enable", "--now", unit])


def ensure_opentofu(release, paths):
    spec = release["opentofu"]
    # A fresh host has no tofu binary yet; treat that as "not installed".
    code, output = command_output(["tofu", "version"]) if shutil.which("tofu") else (1, "")
    if code == 0 and re.search(rf"\bv{re.escape(spec['version'])}\b", output):
        return
    ensure_dir(paths.cache, 0o700)
    deb = paths.cache / spec["filename"]
    temporary = deb.with_name(deb.name + ".download")
    try:
        if not deb.is_file() or sha256_file(deb) != spec["sha256"]:
            run(["curl", "-fsSL", "--retry", "3", "--output", str(temporary), spec["url"]])
            if sha256_file(temporary) != spec["sha256"]:
                raise ProvisionError("OpenTofu package checksum does not match release.json")
            os.replace(temporary, deb)
    finally:
        temporary.unlink(missing_ok=True)
    run(["dpkg", "-i", str(deb)])


def intersect_algorithms(policy, supported_kex, supported_keys):
    signatures = [
        entry["algorithm"] for entry in policy["signatures"] if entry["algorithm"] in supported_keys
    ]
    kex = [name for name in policy["kexAlgorithms"] if name in supported_kex]
    if not signatures or not kex:
        raise ProvisionError(
            "this sshd supports none of the signature or key-exchange algorithms in the SSH policy"
        )
    return signatures, kex


def usable_admin_keys(keys, signatures):
    allowed = set(signatures)
    kept, skipped = [], []
    for key in keys:
        algorithm = key.split(" ", 1)[0]
        if algorithm in allowed:
            kept.append(key)
        else:
            skipped.append(algorithm)
    return kept, skipped


def verify_public_keys(keys):
    with tempfile.TemporaryDirectory(prefix="fleet-public-key-") as directory:
        for index, key in enumerate(keys):
            path = Path(directory) / str(index)
            path.write_text(key + "\n")
            try:
                run(["ssh-keygen", "-l", "-f", str(path)], capture=True)
            except ProvisionError:
                raise ProvisionError("administrator public key was rejected by ssh-keygen") from None


def render_sshd_config(*, user, signatures, kex, host_key_paths, authorized_keys_dir):
    lines = [
        MANAGED_SSHD,
        "# Algorithms are the intersection of services/ssh/policy.json and `sshd -Q`.",
        "# Homedir authorized_keys are ignored. Add keys through the private settings and re-provision.",
        "UsePAM yes",
        "PubkeyAuthentication yes",
        "AuthenticationMethods publickey",
        "PasswordAuthentication no",
        "KbdInteractiveAuthentication no",
        "PermitEmptyPasswords no",
        "PermitRootLogin no",
        f"AllowUsers {user}",
        "AllowAgentForwarding no",
        "X11Forwarding no",
        f"AuthorizedKeysFile {authorized_keys_dir}/%u",
        f"PubkeyAcceptedAlgorithms {','.join(signatures)}",
        f"HostKeyAlgorithms {','.join(signatures)}",
        f"KexAlgorithms {','.join(kex)}",
    ]
    lines.extend(f"HostKey {path}" for path in host_key_paths)
    lines.append("Subsystem sftp internal-sftp")
    return "\n".join(lines) + "\n"


def host_key_path(directory, key_type):
    return directory / f"ssh_host_{key_type.replace('-', '_')}_key"


def ensure_host_key(path, key_type):
    if path.exists():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    run(["ssh-keygen", "-q", "-N", "", "-t", key_type, "-f", str(path)])


def install_sshd(paths, content):
    path = paths.sshd_config
    path.parent.mkdir(parents=True, exist_ok=True)
    dist = path.with_name("sshd_config.fleet-dist")
    if path.exists() and MANAGED_SSHD not in path.read_text(errors="replace") and not dist.exists():
        shutil.copy2(path, dist)
    temporary = path.with_name("sshd_config.fleet-new")
    write_text(temporary, content, 0o644)
    try:
        run(["/usr/sbin/sshd", "-t", "-f", str(temporary)])
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    os.chmod(path, 0o644)
    run(["systemctl", "enable", "--now", "ssh"])
    code, _output = command_output(["systemctl", "cat", "ssh.socket"])
    if code == 0:
        run(["systemctl", "disable", "--now", "ssh.socket"], allowed=(0, 1))
    run(["systemctl", "reload", "ssh"])


def render_sudoers(user):
    if user == "root" or not USER_RE.fullmatch(user):
        raise ProvisionError("invalid administrator username")
    return f"{user} ALL=(ALL) NOPASSWD:ALL\n"


def install_sudoers(user, path):
    content = render_sudoers(user)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    write_text(temporary, content, 0o440)
    try:
        run(["visudo", "-cf", str(temporary)])
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    os.chmod(path, 0o440)


def render_nft(interface):
    if not INTERFACE_RE.fullmatch(interface):
        raise ProvisionError("invalid management interface")
    return (
        "#!/usr/sbin/nft -f\n"
        f"# fleet-managed: new SSH only on {interface}. Other tables are left alone.\n"
        "table inet fleet\n"
        "delete table inet fleet\n"
        "table inet fleet {\n"
        "  chain ssh {\n"
        "    type filter hook input priority -10; policy accept;\n"
        '    iifname "lo" accept\n'
        "    ct state established,related accept\n"
        f'    iifname "{interface}" tcp dport 22 accept\n'
        "    tcp dport 22 drop\n"
        "  }\n"
        "}\n"
    )


def render_firewall_unit(nft_path):
    return (
        "[Unit]\n"
        "Description=Fleet SSH firewall (management interfaces only)\n"
        "After=network-pre.target tailscaled.service\n"
        "Before=ssh.service\n"
        "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart=/usr/sbin/nft -f {nft_path}\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def install_firewall(paths, interface):
    content = render_nft(interface)
    ensure_dir(paths.nft.parent, 0o755)
    write_text(paths.nft, content, 0o644)
    write_text(paths.firewall_unit, render_firewall_unit(paths.nft), 0o644)
    run(["/usr/sbin/nft", "-f", str(paths.nft)])
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "--now", paths.firewall_unit.name])


def tailscale_backend():
    code, output = command_output(["tailscale", "status", "--json"])
    if code not in (0, 1) or not output.strip():
        return ""
    try:
        return json.loads(output).get("BackendState", "")
    except json.JSONDecodeError:
        return ""


def tailscale_up_invocation(settings):
    return [
        "tailscale", "up", "--ssh=false",
        f"--hostname={settings['hostname']}", "--accept-dns=true",
    ]


def ensure_tailscale_up(settings):
    if tailscale_backend() == "Running":
        return
    if not settings.get("tailscale_auth_key"):
        raise ProvisionError(
            "Tailscale is not connected and the settings carry no auth key. Create a key, save it "
            "in the file that tailscale_auth_key_file names, and provision again."
        )
    env = base_env()
    env["TS_AUTHKEY"] = settings["tailscale_auth_key"]
    run(tailscale_up_invocation(settings), env=env)
    if tailscale_backend() != "Running":
        raise ProvisionError("Tailscale did not reach Running; SSH was not restricted")


def git_ssh_command(key_path, known_hosts):
    return shlex.join([
        "ssh", "-i", str(key_path),
        "-o", "IdentitiesOnly=yes",
        "-o", "IdentityAgent=none",
        "-o", "StrictHostKeyChecking=yes",
        "-o", f"UserKnownHostsFile={known_hosts}",
        "-o", "HostKeyAlgorithms=ssh-ed25519",
        "-o", "PasswordAuthentication=no",
        "-o", "KbdInteractiveAuthentication=no",
        "-o", "PreferredAuthentications=publickey",
        "-o", "BatchMode=yes",
    ])


def credential_helper(token_path):
    quoted = shlex.quote(str(token_path))
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"printf '%s\\n' 'username=x-access-token' \"password=$(cat {quoted})\"\n"
    )


def factory_fetch_url(factory):
    url = factory["url"]
    if factory.get("deploy_key"):
        https = re.fullmatch(r"https://github.com/([^/]+)/([^/]+?)(?:\.git)?", url)
        ssh_url = re.fullmatch(r"git@github.com:([^/]+)/([^/]+?)(?:\.git)?", url)
        match = https or ssh_url
        if not match:
            raise ProvisionError("factory deploy key requires a github.com repository URL")
        return f"git@github.com:{match.group(1)}/{match.group(2)}.git"
    if not re.fullmatch(r"https://github.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(?:\.git)?", url):
        raise ProvisionError("factory token requires an https://github.com repository URL")
    return url


def factory_git_env(factory, paths, known_hosts):
    env = base_env()
    env["GIT_TERMINAL_PROMPT"] = "0"
    ensure_dir(paths.private, 0o700)
    if factory.get("deploy_key"):
        key_path = paths.private / "factory-deploy-key"
        text = factory["deploy_key"]
        if not text.endswith("\n"):
            text += "\n"
        write_text(key_path, text, 0o600)
        env["GIT_SSH_COMMAND"] = git_ssh_command(key_path, known_hosts)
        return env
    token_path = paths.private / "factory-token"
    write_text(token_path, factory["token"].strip() + "\n", 0o600)
    helper = paths.private / "factory-credential-helper"
    write_text(helper, credential_helper(token_path), 0o700)
    env["GIT_CONFIG_COUNT"] = "1"
    env["GIT_CONFIG_KEY_0"] = "credential.helper"
    env["GIT_CONFIG_VALUE_0"] = f"!{helper}"
    return env


def valid_ref(ref):
    if not isinstance(ref, str) or not re.fullmatch(r"[A-Za-z0-9._/-]{1,128}", ref):
        return False
    return not ref.startswith(("/", "-")) and ".." not in ref.split("/")


def resolve_ref(dest, ref):
    if not valid_ref(ref):
        raise ProvisionError("invalid factory ref")
    for candidate in (f"origin/{ref}", ref):
        code, _output = command_output(
            ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", f"{candidate}^{{commit}}"]
        )
        if code == 0:
            return candidate
    raise ProvisionError(f"factory ref {ref!r} was not found after fetch")


def sync_factory(settings, paths, known_hosts):
    factory = settings["factory"]
    dest = paths.factory
    env = factory_git_env(factory, paths, known_hosts)
    url = factory_fetch_url(factory)
    if not (dest / ".git").is_dir():
        run(["git", "clone", "--origin", "origin", url, str(dest)], env=env)
    else:
        run(["git", "-C", str(dest), "remote", "set-url", "origin", url], env=env)
    run(["git", "-C", str(dest), "fetch", "--prune", "origin"], env=env)
    status = run(
        ["git", "-C", str(dest), "status", "--porcelain"],
        capture=True, env=env,
    )
    if status.stdout.strip():
        raise ProvisionError(f"{dest} has local changes; move them aside before provisioning again")
    run(["git", "-C", str(dest), "checkout", "--detach", resolve_ref(dest, factory["ref"])], env=env)
    # The factory service runs as the unprivileged factory user. Let it traverse
    # the state directory (no listing) and read the checkout, which holds no
    # secrets; private/, cache/ and the rest of the state stay 0700.
    os.chmod(dest.parent, 0o711)
    run(["chmod", "-R", "go+rX,go-w", str(dest)])
    script = dest / "scripts" / "install.sh"
    if not script.is_file():
        raise ProvisionError("factory checkout has no scripts/install.sh")
    run(["bash", str(script)], cwd=dest, env=base_env())


def validate_factory_config(config):
    """Check the factory host configuration: both GitHub Apps and the project list."""
    if not isinstance(config, dict) or set(config) != {"apps", "projects"}:
        raise ProvisionError("factory_config must set apps and projects")
    apps = config["apps"]
    if not isinstance(apps, dict) or set(apps) != set(FACTORY_ROLES):
        raise ProvisionError("factory_apps must set coder and reviewer")
    for role in FACTORY_ROLES:
        app = apps[role]
        if not isinstance(app, dict) or set(app) != {"client_id", "private_key"}:
            raise ProvisionError(f"factory_apps.{role} must set client_id and private_key")
        if not isinstance(app["client_id"], str) or not FACTORY_CLIENT_ID_RE.fullmatch(app["client_id"]):
            raise ProvisionError(f"factory_apps.{role}.client_id is not a GitHub App client id")
        key = app["private_key"]
        if not isinstance(key, str) or not FACTORY_KEY_PATH_RE.fullmatch(key) or ".." in key:
            raise ProvisionError(f"factory_apps.{role}.private_key must be an absolute path")
    projects = config["projects"]
    if not isinstance(projects, list):
        raise ProvisionError("factory_projects must be a list of owner/name repositories")
    seen = set()
    for repo in projects:
        if (
            not isinstance(repo, str) or not FACTORY_REPO_RE.fullmatch(repo)
            or repo.endswith(".git") or ".." in repo
        ):
            raise ProvisionError(f"factory_projects entry {repo!r} must look like owner/name")
        if repo.lower() in seen:
            raise ProvisionError(f"factory_projects lists {repo} twice")
        seen.add(repo.lower())
    return config


def render_factory_config(config):
    """Render /etc/factory/factory.toml in the format the factory's config parser reads."""
    validate_factory_config(config)
    lines = []
    for role in FACTORY_ROLES:
        if lines:
            lines.append("")
        app = config["apps"][role]
        lines.append(f"[apps.{role}]")
        lines.append(f'client_id = "{app["client_id"]}"')
        lines.append(f'private_key = "{app["private_key"]}"')
    for repo in config["projects"]:
        lines.append("")
        lines.append("[[project]]")
        lines.append(f'repo = "{repo}"')
    return "\n".join(lines) + "\n"


def install_factory_config(settings, paths):
    """Write /etc/factory/factory.toml (root:<factory group>, 0640) atomically.

    Without factory_config in the settings an existing file is left alone.
    The GitHub App private keys the file points at are not managed here; they
    must already be on the host.
    """
    config = settings.get("factory_config")
    if config is None:
        return False
    content = render_factory_config(config)
    path = Path(paths.factory_config)
    try:
        gid = grp.getgrnam(paths.factory_group).gr_gid
    except KeyError as error:
        raise ProvisionError(f"group {paths.factory_group} does not exist; the factory is not installed") from error
    if path.is_symlink():
        raise ProvisionError(f"{path} is a symlink; refusing to replace it")
    if path.exists():
        current = path.stat()
        if (
            path.is_file() and path.read_text() == content
            and stat.S_IMODE(current.st_mode) == 0o640
            and current.st_uid == os.geteuid() and current.st_gid == gid
        ):
            return True
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    try:
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o640)
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o640)
        os.chown(temporary, 0, gid)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return True


def _string(value, label):
    if not isinstance(value, str) or not value:
        raise ProvisionError(f"{label} must be a non-empty string")
    return value


def validate_normalized(settings, policy):
    if not isinstance(settings, dict):
        raise ProvisionError("settings must be an object")
    hostname = _string(settings.get("hostname"), "hostname")
    if not HOSTNAME_RE.fullmatch(hostname):
        raise ProvisionError("hostname must be a single DNS label")
    user = _string(settings.get("admin_user"), "admin_user")
    if user == "root" or not USER_RE.fullmatch(user):
        raise ProvisionError("admin_user must be a non-root account name")
    keys = settings.get("admin_keys")
    algorithms = tuple(entry["algorithm"] for entry in policy["signatures"])
    prefixes = tuple(f"{algorithm} " for algorithm in algorithms)
    if not isinstance(keys, list) or not keys:
        raise ProvisionError("at least one administrator public key is required")
    for key in keys:
        if (
            not isinstance(key, str) or "\n" in key or "\r" in key or len(key) > 4096
            or not key.startswith(prefixes) or "PRIVATE KEY" in key
        ):
            names = " or ".join(algorithms)
            raise ProvisionError(f"administrator keys must be {names} public keys")
    disk = settings.get("disk")
    if not isinstance(disk, dict) or len(disk) != 1 or set(disk) - {"serial", "path", "id_path"}:
        raise ProvisionError("disk must set exactly one of serial, path, or id_path")
    if not DISK_VALUE_RE.fullmatch(next(iter(disk.values()))):
        raise ProvisionError("disk selector contains unsupported characters")
    # None: the host is expected to be on the tailnet already. See ensure_tailscale_up.
    auth = settings.get("tailscale_auth_key")
    if auth is not None and (
        not isinstance(auth, str) or not auth.startswith("tskey-") or any(c.isspace() for c in auth) or len(auth) > 300
    ):
        raise ProvisionError("tailscale auth key must be a single tskey- line")
    interface = settings.get("management_interface", "tailscale0")
    if not INTERFACE_RE.fullmatch(interface):
        raise ProvisionError("invalid management interface")
    for label, pattern in (
        ("locale", r"[A-Za-z0-9_.@-]+"),
        ("keyboard", r"[A-Za-z0-9_-]+"),
        ("timezone", r"[A-Za-z0-9_+/-]+"),
    ):
        value = settings.get(label, "")
        if not isinstance(value, str) or not re.fullmatch(pattern, value) or ".." in value:
            raise ProvisionError(f"invalid {label}")
    passphrase = settings.get("luks_passphrase")
    if passphrase is not None and (
        not isinstance(passphrase, str) or not passphrase or "\n" in passphrase or "\x00" in passphrase
    ):
        raise ProvisionError("LUKS passphrase must be one non-empty line")
    factory = settings.get("factory")
    if not isinstance(factory, dict):
        raise ProvisionError("factory settings are missing")
    if not FACTORY_URL_RE.fullmatch(factory.get("url", "")):
        raise ProvisionError("factory URL must be a github.com repository")
    if not valid_ref(factory.get("ref")):
        raise ProvisionError("invalid factory ref")
    deploy_key = factory.get("deploy_key")
    token = factory.get("token")
    if bool(deploy_key) == bool(token):
        raise ProvisionError("set exactly one factory credential")
    if deploy_key is not None and (not isinstance(deploy_key, str) or "PRIVATE KEY" not in deploy_key):
        raise ProvisionError("factory deploy key must be a private key")
    if token is not None and (
        not isinstance(token, str) or not token.strip() or any(c.isspace() for c in token)
        or "PRIVATE KEY" in token or len(token) > 300
    ):
        raise ProvisionError("factory token must be a single line")
    if settings.get("factory_config") is not None:
        validate_factory_config(settings["factory_config"])
    return settings


def configure_ssh(settings, policy, release, paths):
    version = run(["/usr/sbin/sshd", "-V"], capture=True, allowed=(0, 1))
    advertised = (version.stderr or "") + (version.stdout or "")
    found = re.search(r"OpenSSH_(\d+\.\d+p\d+)", advertised)
    pinned = release["openssh"]["version"]
    if found and found.group(1) != pinned:
        print(f"OpenSSH is {found.group(1)}; release.json expected {pinned}.")
    supported_kex = set(command_output(["ssh", "-Q", "kex"])[1].split())
    supported_keys = set(command_output(["ssh", "-Q", "key"])[1].split())
    signatures, kex = intersect_algorithms(policy, supported_kex, supported_keys)
    missing = [entry["algorithm"] for entry in policy["signatures"] if entry["algorithm"] not in signatures]
    if missing:
        print(
            "This sshd does not implement: " + ", ".join(missing) + ". "
            "Those algorithms stay in the policy and are enabled when sshd advertises them."
        )
    kept, skipped = usable_admin_keys(settings["admin_keys"], signatures)
    if skipped:
        print("Skipping administrator keys this sshd cannot use: " + ", ".join(skipped) + ".")
    if not kept:
        usable = ", ".join(signatures)
        raise ProvisionError(f"none of the administrator keys work with this sshd; it accepts {usable}")
    verify_public_keys(kept)
    ensure_dir(paths.authorized_keys_dir, 0o755)
    write_text(paths.authorized_keys_dir / settings["admin_user"], "".join(f"{key}\n" for key in kept), 0o644)
    selected = [entry for entry in policy["signatures"] if entry["algorithm"] in signatures]
    host_keys = []
    for entry in selected:
        path = host_key_path(paths.ssh_dir, entry["keyType"])
        ensure_host_key(path, entry["keyType"])
        host_keys.append(path)
    config = render_sshd_config(
        user=settings["admin_user"], signatures=signatures, kex=kex,
        host_key_paths=host_keys, authorized_keys_dir=paths.authorized_keys_dir,
    )
    install_sshd(paths, config)


def provision(settings, release, policy, known_hosts, *, paths=None, machine=None, os_release=None, kvm_device=None):
    """Converge one Ubuntu host. Safe to run again. Does not partition or apply OpenTofu."""
    paths = paths or Paths()
    machine = platform.machine() if machine is None else machine
    if os_release is None:
        os_release = Path("/etc/os-release").read_text()
    kvm_device = Path("/dev/kvm" if kvm_device is None else kvm_device)
    known_hosts = Path(known_hosts)
    previous_umask = os.umask(0o077)
    try:
        ensure_dir(paths.state, 0o700)
        lock_path = paths.state / "provision.lock"
        with lock_path.open("a") as lock:
            import fcntl
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as error:
                raise ProvisionError("another provision is already running") from error
            ensure_kvm_device(kvm_device)
            check_platform(machine, os_release, release, kvm_device)
            code, _output = command_output(["getent", "passwd", settings["admin_user"]])
            if code != 0:
                raise ProvisionError(f"administrator {settings['admin_user']} does not exist")
            apt_update()
            apt_install([*release["packages"]["base"], *release["packages"]["kvm"]])
            if not package_available(release["packages"]["incus"]):
                run(["add-apt-repository", "-y", "universe"])
                apt_update()
            apt_install([release["packages"]["incus"]])
            enable_if_present("incus.socket")
            enable_if_present("incus.service")
            run(["usermod", "-aG", "kvm", settings["admin_user"]])
            arch = check_dpkg_arch(release)
            docker_key = paths.apt_keyrings / "docker.asc"
            ensure_dir(paths.apt_keyrings, 0o755)
            install_signing_key(release["docker"]["keyUrl"], docker_key, release["docker"]["fingerprint"])
            tailscale_key = paths.share_keyrings / "tailscale-archive-keyring.gpg"
            ensure_dir(paths.share_keyrings, 0o755)
            install_signing_key(
                release["tailscale"]["keyUrl"], tailscale_key, release["tailscale"]["fingerprint"],
            )
            ensure_dir(paths.apt_sources, 0o755)
            write_text(paths.apt_sources / "fleet-docker.sources", render_deb822(
                uri=release["docker"]["repo"], suite=release["docker"]["suite"],
                component=release["docker"]["component"], signed_by=docker_key, arch=arch,
            ), 0o644)
            write_text(paths.apt_sources / "fleet-tailscale.sources", render_deb822(
                uri=release["tailscale"]["repo"], suite=release["tailscale"]["suite"],
                component=release["tailscale"]["component"], signed_by=tailscale_key, arch=arch,
            ), 0o644)
            apt_update()
            apt_install([release["packages"]["sandboxes"], release["packages"]["tailscale"]])
            ensure_opentofu(release, paths)
            install_sudoers(settings["admin_user"], paths.sudoers)
            configure_ssh(settings, policy, release, paths)
            ensure_tailscale_up(settings)
            sync_factory(settings, paths, known_hosts)
            if install_factory_config(settings, paths):
                print(f"Factory configuration: {paths.factory_config}")
            if tailscale_backend() != "Running":
                raise ProvisionError("Tailscale is not running; SSH was not restricted")
            print(
                f"Restricting new SSH connections to {settings['management_interface']}. "
                "An existing session stays up."
            )
            install_firewall(paths, settings["management_interface"])
        print("Ubuntu provisioning finished.")
        print("Incus is installed. No pool, network, project, or instance was created.")
        print(f"Factory checkout: {paths.factory}")
        print("Run `sbx login` as the administrator to sign in to Docker Sandboxes.")
    finally:
        os.umask(previous_umask)


def load_settings_json(path):
    path = Path(path)
    if path.is_symlink() or not path.is_file():
        raise ProvisionError("settings must be a regular file")
    if path.stat().st_mode & 0o077:
        raise ProvisionError("settings JSON must be mode 0600 or stricter")
    try:
        return json.loads(path.read_text())
    except json.JSONDecodeError as error:
        raise ProvisionError("settings JSON is invalid") from error


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", action="store_true", help="Print the phases and exit")
    parser.add_argument("--settings", type=Path)
    parser.add_argument("--release", type=Path)
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--known-hosts", type=Path)
    parser.add_argument(
        "--render-factory-config", action="store_true",
        help="Print the /etc/factory/factory.toml these settings would write, and exit. Writes nothing.",
    )
    args = parser.parse_args(argv)
    if args.plan:
        print("\n".join(f"{index}. {step}" for index, step in enumerate(PLAN, 1)))
        return 0
    if args.settings is None:
        parser.error("--settings is required")
    if args.render_factory_config:
        try:
            settings = load_settings_json(args.settings)
            config = settings.get("factory_config") if isinstance(settings, dict) else None
            if config is None:
                print(
                    "No factory_config in these settings; an existing "
                    "/etc/factory/factory.toml would be left alone.",
                    file=sys.stderr,
                )
                return 2
            sys.stdout.write(render_factory_config(config))
        except ProvisionError as error:
            print(f"ubuntu provision: {error}", file=sys.stderr)
            return 1
        return 0
    try:
        if os.geteuid() != 0:
            raise ProvisionError("run the Ubuntu provisioner as root")
        release = load_release(args.release)
        policy = load_policy(args.policy)
        known = args.known_hosts or resolve_support_file(
            "github_known_hosts", ("services", "ubuntu", "github_known_hosts"),
        )
        settings = validate_normalized(load_settings_json(args.settings), policy)
        provision(settings, release, policy, known)
    except ProvisionError as error:
        print(f"ubuntu provision: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
