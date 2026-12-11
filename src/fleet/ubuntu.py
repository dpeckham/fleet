"""Ubuntu autoinstall rendering and provision-bundle transfer.

Host-specific values come from a mode-0600 settings file. Generated media and
bundles contain those secrets and stay under private/ or outside the checkout.
"""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
from functools import lru_cache
from pathlib import Path

import tomlkit

from .inventory import FleetError, root_dir

AUTOINSTALL_PACKAGES = (
    "openssh-server", "python3", "curl", "ca-certificates", "gnupg", "git",
)
ALLOWED_SETTINGS = {
    "hostname", "admin_user", "admin_keys_file",
    "disk_serial", "disk_path", "disk_id_path",
    "luks_passphrase_file", "console_password_file", "tailscale_auth_key_file",
    "management_interface", "locale", "keyboard", "timezone",
    "factory_url", "factory_ref", "factory_deploy_key", "factory_token_file",
    "factory_projects", "factory_apps",
}
DEFAULT_FACTORY_URL = "https://github.com/dpeckham/factory.git"
DEFAULT_FACTORY_REF = "main"
EMBED_RE = re.compile(r"[A-Za-z0-9_.:/@+-]+")


@lru_cache
def provision_module():
    path = root_dir() / "scripts" / "ubuntu_provision.py"
    spec = importlib.util.spec_from_file_location("ubuntu_provision", path)
    module = importlib.util.module_from_spec(spec)
    # dataclasses look up the module in sys.modules while the class body runs.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def load_release():
    try:
        return provision_module().load_release(root_dir() / "services" / "ubuntu" / "release.json")
    except provision_module().ProvisionError as error:
        raise FleetError(str(error)) from error


def load_policy():
    return json.loads((root_dir() / "services" / "ssh" / "policy.json").read_text())


def assert_outside_checkout(path, label):
    try:
        relative = Path(path).resolve().relative_to(root_dir().resolve())
    except ValueError:
        return
    if not relative.parts or relative.parts[0] != "private":
        raise FleetError(f"{label} must be under private/ or outside the checkout")


def assert_private_file(path, label):
    path = Path(path)
    if path.is_symlink():
        raise FleetError(f"{label} must not be a symlink")
    if not path.is_file():
        raise FleetError(f"{label} must be a regular file")
    if path.stat().st_mode & 0o077:
        raise FleetError(f"{label} must be mode 0600 or stricter")
    assert_outside_checkout(path, label)


def resolve_user_path(value, base):
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(base) / path
    if path.is_symlink():
        raise FleetError(f"{path} must not be a symlink")
    return path


def read_secret(value, base, label):
    path = resolve_user_path(value, base)
    assert_private_file(path, label)
    return path.read_text()


def tailscale_auth_key(raw, base, *, required):
    """The key that joins the host to the tailnet, or None when it is not needed.

    The key is used once, at the first join. The runbook has it deleted after
    the install, so provisioning a host that is already on the tailnet must not
    ask for it again. Building install media always needs it.
    """
    name = raw.get("tailscale_auth_key_file")
    if name is None:
        if required:
            raise FleetError("settings must set tailscale_auth_key_file")
        return None
    if not required and not resolve_user_path(name, base).exists():
        return None
    return read_secret(name, base, "tailscale_auth_key_file").strip()


def normalize(raw, base, *, tailscale_key_required=True):
    if not isinstance(raw, dict):
        raise FleetError("settings file must be a TOML table")
    unknown = sorted(set(raw) - ALLOWED_SETTINGS)
    if unknown:
        raise FleetError("unknown settings: " + ", ".join(unknown))
    for key in ("hostname", "admin_user", "admin_keys_file"):
        if key not in raw:
            raise FleetError(f"settings must set {key}")
    disk_fields = [key for key in ("disk_serial", "disk_path", "disk_id_path") if key in raw]
    if len(disk_fields) != 1:
        raise FleetError("set exactly one of disk_serial, disk_path, or disk_id_path")
    credentials = [key for key in ("factory_deploy_key", "factory_token_file") if key in raw]
    if len(credentials) != 1:
        raise FleetError("set exactly one of factory_deploy_key or factory_token_file")
    key_text = read_secret(raw["admin_keys_file"], base, "admin_keys_file")
    if "PRIVATE KEY" in key_text:
        raise FleetError("admin_keys_file must contain public keys only")
    admin_keys = [
        line.strip() for line in key_text.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    admin_keys = list(dict.fromkeys(admin_keys))
    auth = tailscale_auth_key(raw, base, required=tailscale_key_required)
    disk_field = disk_fields[0]
    disk_value = raw[disk_field]
    if not isinstance(disk_value, str):
        raise FleetError(f"{disk_field} must be a string")
    factory = {
        "url": raw.get("factory_url", DEFAULT_FACTORY_URL),
        "ref": raw.get("factory_ref", DEFAULT_FACTORY_REF),
        "deploy_key": None,
        "token": None,
    }
    if "factory_deploy_key" in raw:
        factory["deploy_key"] = read_secret(raw["factory_deploy_key"], base, "factory_deploy_key")
    else:
        factory["token"] = read_secret(raw["factory_token_file"], base, "factory_token_file").strip()
    settings = {
        "hostname": raw["hostname"],
        "admin_user": raw["admin_user"],
        "admin_keys": admin_keys,
        "disk": {disk_field.removeprefix("disk_"): disk_value},
        "luks_passphrase": None,
        "tailscale_auth_key": auth,
        "management_interface": raw.get("management_interface", "tailscale0"),
        "locale": raw.get("locale", "en_US.UTF-8"),
        "keyboard": raw.get("keyboard", "us"),
        "timezone": raw.get("timezone", "Etc/UTC"),
        "factory": factory,
    }
    if "factory_projects" in raw or "factory_apps" in raw:
        if "factory_projects" not in raw or "factory_apps" not in raw:
            raise FleetError("set both factory_projects and factory_apps, or neither")
        factory_config = {"apps": raw["factory_apps"], "projects": raw["factory_projects"]}
        module = provision_module()
        try:
            module.validate_factory_config(factory_config)
        except module.ProvisionError as error:
            raise FleetError(str(error)) from error
        settings["factory_config"] = factory_config
    if "luks_passphrase_file" in raw:
        phrase = read_secret(raw["luks_passphrase_file"], base, "luks_passphrase_file")
        if phrase.endswith("\n"):
            phrase = phrase[:-1]
        settings["luks_passphrase"] = phrase
    return settings


def load_settings(path, *, tailscale_key_required=True):
    """Read and check the private settings. Provisioning passes tailscale_key_required=False."""
    path = Path(path)
    assert_private_file(path, "settings file")
    try:
        parsed = tomlkit.parse(path.read_text())
        raw = parsed.unwrap() if hasattr(parsed, "unwrap") else dict(parsed)
    except tomlkit.exceptions.ParseError as error:
        raise FleetError("invalid settings TOML") from error
    settings = normalize(raw, path.parent, tailscale_key_required=tailscale_key_required)
    module = provision_module()
    try:
        module.validate_normalized(settings, load_policy())
    except module.ProvisionError as error:
        raise FleetError(str(error)) from error
    verify = module.verify_public_keys
    try:
        verify(settings["admin_keys"])
    except module.ProvisionError as error:
        raise FleetError(str(error)) from error
    release = load_release()
    implemented = set(release["openssh"]["signatures"])
    if not any(key.split(" ", 1)[0] in implemented for key in settings["admin_keys"]):
        version = release["openssh"]["version"]
        names = " or ".join(release["openssh"]["signatures"])
        raise FleetError(
            f"Include an administrator key Ubuntu OpenSSH {version} can authenticate ({names}) "
            "so the first login works. ssh-mldsa44-ed25519 remains accepted and is enabled "
            "when this sshd advertises it."
        )
    return settings


def hash_password(password):
    result = subprocess.run(
        ["openssl", "passwd", "-6", "-stdin"],
        input=password + "\n", text=True, capture_output=True, check=False,
    )
    if result.returncode != 0 or not result.stdout.startswith("$6$"):
        raise FleetError("openssl did not return a SHA-512 password hash")
    return result.stdout.strip()


def random_password_hash():
    return hash_password(secrets.token_urlsafe(32))


def console_password_hash(path):
    path = Path(path)
    assert_private_file(path, "settings file")
    parsed = tomlkit.parse(path.read_text())
    raw = parsed.unwrap() if hasattr(parsed, "unwrap") else dict(parsed)
    if "console_password_file" not in raw:
        return random_password_hash()
    phrase = read_secret(raw["console_password_file"], path.parent, "console_password_file")
    if phrase.endswith("\n"):
        phrase = phrase[:-1]
    if not phrase or "\n" in phrase:
        raise FleetError("console password must be one non-empty line")
    return hash_password(phrase)


def bash_quote(value):
    if not isinstance(value, str) or not EMBED_RE.fullmatch(value):
        raise FleetError("refusing to embed an unsafe value in the first-boot script")
    return "'" + value + "'"


def render_firstboot(settings, release):
    tailscale = release["tailscale"]
    return "\n".join((
        "#!/bin/bash",
        "# Generated from services/ubuntu/release.json. Safe to rerun. Does not print the auth key.",
        "set -euo pipefail",
        "umask 077",
        f"key_url={bash_quote(tailscale['keyUrl'])}",
        f"expected_fpr={bash_quote(tailscale['fingerprint'])}",
        f"repo_uri={bash_quote(tailscale['repo'])}",
        f"suite={bash_quote(tailscale['suite'])}",
        f"host_name={bash_quote(settings['hostname'])}",
        "keyfile=/var/lib/fleet/private/tailscale-authkey",
        "keyring=/usr/share/keyrings/tailscale-archive-keyring.gpg",
        "sources=/etc/apt/sources.list.d/fleet-tailscale.sources",
        "install -d -m 0700 /var/lib/fleet /var/lib/fleet/private",
        "install -d -m 0755 /usr/share/keyrings",
        'if ! command -v tailscale >/dev/null 2>&1; then',
        "  tmp=$(mktemp)",
        '  curl -fsSL --retry 3 --output "$tmp" "$key_url"',
        "  found=$(gpg --batch --show-keys --with-colons \"$tmp\" | awk -F: '$1 == \"fpr\" { print toupper($10) }')",
        "  ok=0",
        '  while IFS= read -r item; do',
        '    if [ "$item" = "$expected_fpr" ]; then',
        "      ok=1",
        "    fi",
        '  done <<< "$found"',
        '  if [ "$ok" -ne 1 ]; then',
        '    rm -f "$tmp"',
        '    echo "Tailscale signing key fingerprint mismatch" >&2',
        "    exit 1",
        "  fi",
        '  install -m 0644 "$tmp" "$keyring"',
        '  rm -f "$tmp"',
        '  cat > "$sources" << EOF',
        "Types: deb",
        "URIs: ${repo_uri}",
        "Suites: ${suite}",
        "Components: main",
        "Signed-By: ${keyring}",
        "EOF",
        "  apt_ok=0",
        "  for _attempt in 1 2 3 4 5; do",
        "    if apt-get update; then",
        "      apt_ok=1",
        "      break",
        "    fi",
        "    sleep 5",
        "  done",
        '  if [ "$apt_ok" -ne 1 ]; then',
        '    echo "apt-get update failed" >&2',
        "    exit 1",
        "  fi",
        "  DEBIAN_FRONTEND=noninteractive apt-get install -y tailscale",
        "fi",
        "backend=Missing",
        'if status=$(tailscale status --json 2>/dev/null); then',
        "  backend=$(printf '%s\\n' \"$status\" | python3 -c 'import json,sys; print(json.load(sys.stdin).get(\"BackendState\", \"\"))')",
        "fi",
        'if [ "$backend" != "Running" ]; then',
        '  if [ ! -s "$keyfile" ]; then',
        '    echo "Tailscale is not up and no auth key is left; rerun fleet ubuntu provision" >&2',
        "    exit 1",
        "  fi",
        '  TS_AUTHKEY=$(cat "$keyfile")',
        "  export TS_AUTHKEY",
        '  tailscale up --ssh=false --hostname="$host_name" --accept-dns=true',
        "  unset TS_AUTHKEY",
        "fi",
        'if [ -f "$keyfile" ]; then',
        '  shred -u "$keyfile" 2>/dev/null || rm -f "$keyfile"',
        "fi",
        "",
    ))


def sudoers_late_command(user):
    line = shlex.quote(f"{user} ALL=(ALL) NOPASSWD:ALL")
    script = (
        "set -euo pipefail; "
        "install -d -m 0755 /etc/sudoers.d; "
        f"printf '%s\\n' {line} > /etc/sudoers.d/fleet-admin; "
        "chmod 0440 /etc/sudoers.d/fleet-admin; "
        "visudo -cf /etc/sudoers.d/fleet-admin"
    )
    return ["curtin", "in-target", "--", "bash", "-c", script]


def storage_layout(settings):
    match = dict(settings["disk"])
    if settings.get("luks_passphrase"):
        return {
            "name": "lvm",
            "match": match,
            "sizing-policy": "all",
            "password": settings["luks_passphrase"],
        }
    return {"name": "direct", "match": match}


def build_autoinstall(settings, release, password_hash, firstboot):
    user = settings["admin_user"]
    return {
        "autoinstall": {
            "version": 1,
            "interactive-sections": [],
            "refresh-installer": {"update": False},
            "locale": settings["locale"],
            "keyboard": {"layout": settings["keyboard"]},
            "timezone": settings["timezone"],
            "identity": {
                "hostname": settings["hostname"],
                "username": user,
                "realname": user,
                "password": password_hash,
            },
            "ssh": {
                "install-server": True,
                "allow-pw": False,
                # The installer sshd can only use algorithms this release implements.
                # Other policy keys stay in the settings and are installed once sshd advertises them.
                "authorized-keys": [
                    key for key in settings["admin_keys"]
                    if key.split(" ", 1)[0] in set(release["openssh"]["signatures"])
                ],
            },
            "storage": {"layout": storage_layout(settings)},
            "packages": list(AUTOINSTALL_PACKAGES),
            "late-commands": [sudoers_late_command(user)],
            "user-data": {
                "write_files": [
                    {
                        "path": "/var/lib/fleet/private/tailscale-authkey",
                        "permissions": "0600",
                        "owner": "root:root",
                        "content": settings["tailscale_auth_key"] + "\n",
                    },
                    {
                        "path": "/usr/local/sbin/fleet-ubuntu-firstboot.sh",
                        "permissions": "0700",
                        "owner": "root:root",
                        "content": firstboot,
                    },
                ],
                "runcmd": [["/usr/local/sbin/fleet-ubuntu-firstboot.sh"]],
            },
            "shutdown": "reboot",
        }
    }


def dump_autoinstall(document):
    return "#cloud-config\n" + json.dumps(document, indent=2) + "\n"


def render_meta_data(settings):
    hostname = settings["hostname"]
    return f"instance-id: fleet-{hostname}\nlocal-hostname: {hostname}\n"


def render_boot_text(release):
    iso = release["iso"]
    version = release["version"]
    return "\n".join((
        f"Ubuntu {version} LTS autoinstall media",
        "",
        "1. Download the official live-server ISO and check it before writing it to a USB drive:",
        f"   {iso['url']}",
        "   sha256sum -c << 'EOF'",
        f"   {iso['sha256']} *{iso['name']}",
        "   EOF",
        "2. Write that ISO to one USB drive. Do not modify the ISO.",
        "3. Write seed.iso (from fleet ubuntu autoinstall --media) to a second USB drive,",
        "   or copy user-data, meta-data, and vendor-data to a volume labeled CIDATA.",
        "4. Boot the server from the Ubuntu USB. At the boot menu, edit the kernel line",
        "   and append: autoinstall",
        "   If the installer still asks questions, reboot and append: autoinstall ds=nocloud",
        "5. The installer erases only the disk named in the private settings.",
        "6. After reboot, read every host-key fingerprint on the console:",
        "   for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -l -f \"$key\"; done",
        "   Put the ones you compared into known_hosts yourself. Fleet will not connect",
        "   until that entry exists, and it will not keyscan the host.",
        "7. Run fleet ubuntu provision. See docs/ubuntu.md.",
        "",
        "user-data contains the Tailscale auth key. Delete this directory and the seed USB",
        "after the machine has joined the tailnet, and revoke a reusable auth key.",
        "",
    ))


def write_secret(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w") as stream:
        stream.write(content)
        stream.flush()
        os.fsync(stream.fileno())
    os.chmod(path, 0o600)
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        path.unlink()
        raise FleetError(f"refusing to leave {path} readable by other users")


def default_autoinstall_output(settings_path, settings):
    return Path(settings_path).resolve().parent / settings["hostname"] / "autoinstall"


def write_autoinstall(settings, release, output, *, media=False, settings_path=None):
    if not settings.get("tailscale_auth_key"):
        raise FleetError("install media needs the Tailscale auth key: set tailscale_auth_key_file")
    output = Path(output)
    assert_outside_checkout(output, "autoinstall output")
    if output.exists() and (output.is_symlink() or output.is_file()):
        raise FleetError("autoinstall output must be a directory")
    output.mkdir(parents=True, exist_ok=True)
    os.chmod(output, 0o700)
    password_hash = console_password_hash(settings_path) if settings_path else random_password_hash()
    firstboot = render_firstboot(settings, release)
    document = build_autoinstall(settings, release, password_hash, firstboot)
    files = {
        "user-data": dump_autoinstall(document),
        "meta-data": render_meta_data(settings),
        "vendor-data": "#cloud-config\n{}\n",
        "BOOT.txt": render_boot_text(release),
        "firstboot.sh": firstboot,
    }
    for name, content in files.items():
        write_secret(output / name, content)
    if media:
        build_seed_iso(output)
    return output


def build_seed_iso(directory):
    iso = Path(directory) / "seed.iso"
    command = [
        "xorriso", "-as", "mkisofs", "-output", str(iso),
        "-volid", "CIDATA", "-joliet", "-rock",
        str(directory / "user-data"),
        str(directory / "meta-data"),
        str(directory / "vendor-data"),
    ]
    try:
        subprocess.run(command, check=True)
    except OSError as error:
        raise FleetError("xorriso is required for --media; the config files were still written") from error
    except subprocess.CalledProcessError as error:
        raise FleetError(f"xorriso failed (exit {error.returncode})") from error
    os.chmod(iso, 0o600)


def bundle_settings(settings):
    """Settings the host needs. Disk passphrase stays in the autoinstall file only."""
    published = {key: value for key, value in settings.items() if key != "luks_passphrase"}
    return published


def write_bundle(directory, settings):
    directory = Path(directory)
    assert_outside_checkout(directory, "provision bundle")
    if directory.exists():
        raise FleetError("bundle directory already exists; choose a new path")
    directory.mkdir(parents=True)
    os.chmod(directory, 0o700)
    mapping = {
        "ubuntu_provision.py": root_dir() / "scripts" / "ubuntu_provision.py",
        "release.json": root_dir() / "services" / "ubuntu" / "release.json",
        "policy.json": root_dir() / "services" / "ssh" / "policy.json",
        "github_known_hosts": root_dir() / "services" / "ubuntu" / "github_known_hosts",
    }
    for name, source in mapping.items():
        if not source.is_file():
            raise FleetError(f"missing {source}")
        target = directory / name
        shutil.copyfile(source, target)
        os.chmod(target, 0o600)
    write_secret(directory / "settings.json", json.dumps(bundle_settings(settings), indent=2) + "\n")
    return directory


def bundle_tarball(directory):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(Path(directory).rglob("*")):
            if path.is_file() and not path.is_symlink():
                archive.add(path, arcname=str(Path("provision-bundle") / path.relative_to(directory)))
    return buffer.getvalue()


def remote_shell(directory):
    payload = base64.b64encode(bundle_tarball(directory)).decode()
    wrapped = "\n".join(payload[index:index + 76] for index in range(0, len(payload), 76))
    return (
        "#!/bin/bash\n"
        "set -euo pipefail\n"
        "umask 077\n"
        "mkdir -p /var/lib/fleet\n"
        "rm -rf /var/lib/fleet/provision-bundle\n"
        "base64 -d << 'END_BUNDLE' | tar -xz --no-same-owner -C /var/lib/fleet\n"
        f"{wrapped}\n"
        "END_BUNDLE\n"
        "chmod 0700 /var/lib/fleet/provision-bundle\n"
        "find /var/lib/fleet/provision-bundle -type f -exec chmod 0600 {} +\n"
        "exec python3 /var/lib/fleet/provision-bundle/ubuntu_provision.py \\\n"
        "  --settings /var/lib/fleet/provision-bundle/settings.json \\\n"
        "  --release /var/lib/fleet/provision-bundle/release.json \\\n"
        "  --policy /var/lib/fleet/provision-bundle/policy.json \\\n"
        "  --known-hosts /var/lib/fleet/provision-bundle/github_known_hosts\n"
    )


def plan_text():
    script = root_dir() / "scripts" / "ubuntu_provision.py"
    result = subprocess.run(
        [sys.executable, str(script), "--plan"],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        raise FleetError(result.stderr.strip() or "ubuntu provisioner --plan failed")
    return result.stdout


def provision_remote(host, settings):
    from . import runner

    with tempfile.TemporaryDirectory(prefix="fleet-ubuntu-") as temporary:
        bundle = Path(temporary) / "bundle"
        write_bundle(bundle, settings)
        script = remote_shell(bundle)
        if ("StrictHostKey" + "Checking=no") in script or ("ssh-" + "keyscan") in script:
            raise FleetError("refusing to provision with host-key checking disabled")
        runner.run(host, ["sudo", "-n", "bash", "-s", "--"], stdin=script)
