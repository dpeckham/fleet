#!/usr/bin/env python3
"""Adopt an already-installed NixOS host. Never install an OS or partition disks."""

import argparse
import hashlib
import ipaddress
import json
import os
import platform
import pwd
import re
import runpy
import shutil
import socket
import stat
import subprocess
import tempfile
from pathlib import Path

PHASES = (
    "Check this is an installed x86_64 NixOS system, not a live installer.",
    "Discover hardware and prepare private configuration without replacing existing settings.",
    "Build the host configuration; request approval before activating it.",
    "Enroll the host in Tailscale if necessary.",
    "Build the Rakazo image and review an OpenTofu plan; request approval before applying.",
    "Update an existing guest in place only if needed and explicitly approved.",
    "Enroll the guest, configure private HTTPS, and check application readiness.",
    "Offer a private first-account setup link.",
)
PUBLIC_INPUTS = ("flake.nix", "flake.lock", "nix", "infra", "services", "scripts")
SSH_POLICY = json.loads((Path(__file__).resolve().parents[1] / "services/ssh/policy.json").read_text())
SIGNATURE_ALGORITHMS = tuple(entry["algorithm"] for entry in SSH_POLICY["signatures"])
ACCEPTED_KEYS = " or ".join(SIGNATURE_ALGORITHMS)


def run(command, *, capture=False, allowed=(0,), env=None):
    result = subprocess.run(
        [str(arg) for arg in command], check=False, text=True,
        stdout=subprocess.PIPE if capture else None, env=env,
    )
    if result.returncode not in allowed:
        raise RuntimeError(f"{command[0]} failed (exit {result.returncode}); no later phase was run.")
    return result


def approve(message):
    return input(f"{message} [y/N] ").strip().lower() in ("y", "yes")


def private_directory(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError("State directories must be owned by the operator and must not be symlinks.")
    path.chmod(0o700)


def check_host():
    if os.geteuid() != 0:
        raise ValueError("Run bootstrap with sudo from the host console.")
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise ValueError("This bootstrap is for the AMD Linux host. macOS/Lima is unchanged.")
    if platform.freedesktop_os_release().get("ID") != "nixos":
        raise ValueError("Install NixOS normally first; bootstrap does not install an OS.")
    filesystem = run(["findmnt", "--noheadings", "--output", "FSTYPE", "/"], capture=True).stdout.strip()
    if filesystem in ("overlay", "tmpfs", "squashfs", "iso9660") or not Path("/boot").is_mount():
        raise ValueError("Run from installed NixOS with its EFI partition mounted, not the ISO.")
    if not Path("/dev/kvm").exists():
        raise ValueError("Hardware virtualization is unavailable; check firmware AMD SVM settings.")


def snapshot(source, state):
    """Keep the reviewed public inputs locally; never overwrite an operator's checkout."""
    revision = hashlib.sha256(str(source).encode()).hexdigest()[:20]
    releases = state / "releases"
    private_directory(releases)
    destination = releases / revision
    if destination.exists():
        if not (destination / ".fleet-complete").is_file():
            raise ValueError("An incomplete source snapshot exists; inspect it before retrying.")
        return destination
    destination.mkdir(mode=0o700)
    ignore = shutil.ignore_patterns(
        ".terraform", "__pycache__", "*.tfstate*", "*.tfvars", "*.tfvars.json",
        "*.tfplan", ".env", "*.key", "private",
    )
    for name in PUBLIC_INPUTS:
        item = source / name
        if item.is_dir():
            shutil.copytree(item, destination / name, ignore=ignore, symlinks=True)
        else:
            shutil.copy2(item, destination / name)
    (destination / ".fleet-complete").touch(mode=0o600)
    return destination


def record_current(source, state):
    current = state / "current"
    if current.exists() and not current.is_symlink():
        raise ValueError("Refusing to replace a non-symlink at the managed current-source path.")
    with tempfile.TemporaryDirectory(prefix=".current-", dir=state) as temporary:
        link = Path(temporary) / "source"
        link.symlink_to(source, target_is_directory=True)
        link.replace(current)


def select_bridge(routes):
    networks = [
        ipaddress.ip_network(route["dst"], strict=False)
        for route in routes if route.get("dst") not in (None, "default", "0.0.0.0/0")
    ]
    for number in range(73, 90):
        candidate = ipaddress.ip_interface(f"10.{number}.0.1/24")
        if not any(
            candidate.version == network.version and candidate.network.overlaps(network)
            for network in networks
        ):
            return str(candidate)
    raise ValueError("No candidate bridge subnet is free; supply a private infra.tfvars.json.")


def administrator(requested):
    if requested:
        user = requested
    elif os.environ.get("SUDO_USER", "root") != "root":
        user = os.environ["SUDO_USER"]
    else:
        candidates = [entry.pw_name for entry in pwd.getpwall() if 1000 <= entry.pw_uid < 65534]
        user = candidates[0] if len(candidates) == 1 else input("Administrator username: ").strip()
    if user == "root" or not re.fullmatch(r"[a-z_][a-z0-9_-]*", user):
        raise ValueError("Choose a non-root administrator username.")
    return user


def policy_key(key):
    """Whether an authorized_keys line is a bare public key of a policy signature type."""
    return isinstance(key, str) and key.startswith(tuple(f"{algorithm} " for algorithm in SIGNATURE_ALGORITHMS))


def authorized_keys(user, requested):
    home = Path(pwd.getpwnam(user).pw_dir)
    candidates = [Path(requested)] if requested else [
        Path("/etc/ssh/authorized_keys.d") / user, home / ".ssh/authorized_keys",
    ]
    keys = []
    for path in candidates:
        if path.is_file():
            keys.extend(line.strip() for line in path.read_text().splitlines()
                        if line.strip() and not line.lstrip().startswith("#"))
    # Auto-discovery may skip keys outside the policy, but an explicitly supplied
    # file must satisfy it in full rather than silently discarding its contents.
    if not requested:
        keys = [key for key in keys if policy_key(key)]
    elif keys:
        validate_admin_keys(keys)
        return list(dict.fromkeys(keys))
    if not keys:
        answer = input(f"Paste your {ACCEPTED_KEYS} public key, or enter its file path: ").strip()
        if "PRIVATE KEY" in answer:
            raise ValueError("Only a public key is accepted. Never paste a private key.")
        if re.match(r"^(ssh|ecdsa|sk)-", answer):
            keys = [answer]
        else:
            path = Path(answer).expanduser()
            keys = [line.strip() for line in path.read_text().splitlines()
                    if line.strip() and not line.lstrip().startswith("#")]
    validate_admin_keys(keys)
    return list(dict.fromkeys(keys))


def validate_admin_keys(keys):
    if not isinstance(keys, list) or not keys or any(
        not policy_key(key) or "\n" in key or "\r" in key for key in keys
    ):
        raise ValueError(
            f"Administrator keys must be {ACCEPTED_KEYS}; ed25519-sk, RSA, ECDSA "
            "and experimental ML-DSA keys are not accepted."
        )
    with tempfile.TemporaryDirectory(prefix="fleet-public-key-") as directory:
        for index, key in enumerate(keys):
            path = Path(directory) / str(index)
            path.write_text(key + "\n")
            run(["ssh-keygen", "-l", "-f", path], capture=True)


def prepare_private(source, state, args):
    private = state / "private"
    private_directory(private)
    create_once = runpy.run_path(str(source / "services/rakazo/initialise.py"))["create_once"]
    inventory = runpy.run_path(str(source / "scripts/discover-host.py"))
    if not (private / "hardware.json").exists():
        inventory["write_private"](private / "hardware.json", inventory["collect"]("Linux"))
    hardware = private / "hardware-configuration.nix"
    if not hardware.exists():
        create_once(hardware, run(["nixos-generate-config", "--show-hardware-config"], capture=True).stdout)
    host = private / "host.nix"
    if not host.exists():
        user = administrator(args.admin_user)
        keys = authorized_keys(user, args.ssh_key)
        zone = str(Path("/etc/localtime").resolve()).split("/zoneinfo/")[-1]
        settings = {
            "networking": {"hostName": socket.gethostname()},
            "time": {"timeZone": zone if not zone.startswith("/") else "UTC"},
            "fleet": {"adminUser": user, "adminKeys": keys, "managementInterfaces": ["tailscale0"]},
        }
        create_once(private / "host-settings.json", json.dumps(settings, indent=2) + "\n")
        create_once(host, "{ ... }: builtins.fromJSON (builtins.readFile ./host-settings.json)\n")
    # Check generated settings on reruns too, before building or activating SSH.
    settings_path = private / "host-settings.json"
    if settings_path.exists():
        stored = json.loads(settings_path.read_text())
        validate_admin_keys(stored["fleet"]["adminKeys"])
    variables = private / "infra.tfvars.json"
    if not variables.exists():
        routes = json.loads(run(["ip", "-json", "route", "show", "table", "all"], capture=True).stdout)
        create_once(variables, json.dumps({
            "bridge_address": select_bridge(routes),
            "rakazo_cpus": 4, "rakazo_memory": "12GiB", "rakazo_disk": "100GiB",
        }, indent=2) + "\n")
    return private


def tailscale_status(prefix):
    return json.loads(run([*prefix, "tailscale", "status", "--json"], capture=True, allowed=(0, 1)).stdout)


def enroll(prefix):
    status = tailscale_status(prefix)
    if status.get("BackendState") != "Running":
        run([*prefix, "tailscale", "up"])
        status = tailscale_status(prefix)
    if status.get("BackendState") != "Running":
        raise ValueError("Tailscale enrollment is incomplete; rerun after authorizing the device.")
    return status


def converge(source, state, private, *, account_setup=False):
    env = dict(os.environ, FLEET_PRIVATE_DIR=str(private))
    flake = f"path:{source}"
    host_system = state / "host-system"
    run(["nix", "build", "--impure",
         f"{flake}#nixosConfigurations.host.config.system.build.toplevel",
         "--out-link", host_system], env=env)
    target = host_system.resolve()
    if Path("/run/current-system").resolve() != target:
        print("Host policy: key-only SSH via Tailscale; local-only Incus API; no disk formatting.")
        run(["nix", "store", "diff-closures", "/run/current-system", target])
        if not approve("Activate this host configuration? Run from the console; LAN SSH will close."):
            raise ValueError("Host activation declined. Private configuration and the build are preserved.")
        run(["nix-env", "--profile", "/nix/var/nix/profiles/system", "--set", target])
        run([target / "bin/switch-to-configuration", "switch"])
    enroll([])
    run(["systemctl", "start", "incus.service"])

    image = state / "rakazo-image"
    run(["nix", "build", f"{flake}#rakazo-image", "--out-link", image])
    tofu_state = state / "tofu"
    private_directory(tofu_state)
    # Provider caches/backend metadata must not mutate the flake source: doing so
    # changes its content address and can make a just-created image look outdated.
    work = tofu_state / "work"
    private_directory(work)
    work = work / source.name
    private_directory(work)
    for original in (source / "infra/incus").iterdir():
        if original.suffix == ".tf" or original.name == ".terraform.lock.hcl":
            target_file = work / original.name
            if not target_file.exists():
                shutil.copyfile(original, target_file)
                target_file.chmod(0o600)
    tofu = ["tofu", f"-chdir={work}"]
    run([*tofu, "init", "-input=false", f"-backend-config=path={tofu_state / 'terraform.tfstate'}"])
    plan = private / "rakazo.tfplan"
    result = run([
        *tofu, "plan", "-input=false", "-detailed-exitcode",
        f"-var-file={private / 'infra.tfvars.json'}",
        f"-var=image_directory={image.resolve()}", f"-out={plan}",
    ], allowed=(0, 2))
    if result.returncode == 2:
        if not approve("Apply the infrastructure plan shown above?"):
            raise ValueError("Infrastructure apply declined. No later phase was run.")
        run([*tofu, "apply", "-input=false", plan])

    guest = ["incus", "--project", "fleet-services", "exec", "rakazo", "--"]
    desired = run(["nix", "eval", "--raw",
                   f"{flake}#nixosConfigurations.rakazo.config.system.build.toplevel.outPath"],
                  capture=True).stdout.strip()
    current = run([*guest, "readlink", "-f", "/run/current-system"], capture=True).stdout.strip()
    if current != desired:
        if not approve("Update the existing guest OS/application in place? A restorable backup is required."):
            raise ValueError("Guest update declined; the existing guest was left in place.")
        run(["/run/current-system/sw/bin/fleet-rakazo-update", "--apply"])
    run([*guest, "systemctl", "start", "rakazo.service"])
    status = enroll(guest)
    hostname = status.get("Self", {}).get("DNSName", "").rstrip(".")
    if not hostname or not re.fullmatch(r"[a-zA-Z0-9.-]+\.ts\.net", hostname):
        raise ValueError("The guest needs a Tailscale DNS name with tailnet HTTPS enabled.")
    origin = f"https://{hostname}"
    existing = run([*guest, "cat", "/var/lib/rakazo/site.env"], capture=True).stdout
    if f"WEB_ORIGIN={origin}\n" not in existing:
        run([*guest, "fleet-rakazo-configure", origin])
        run([*guest, "systemctl", "restart", "rakazo.service"])
    run([*guest, "tailscale", "serve", "--bg", "--yes", "http://127.0.0.1:5173"])
    run([*guest, "fleet-rakazo", "check"])
    print(f"Rakazo is ready at {origin}. Restrict access with your tailnet grants.")
    marker = private / "account-setup-offered"
    if account_setup or not marker.exists():
        print("First-account setup link (private credential; not saved by fleet):")
        result = run([*guest, "fleet-rakazo", "first-account"], allowed=(0, 1))
        if result.returncode == 0:
            marker.touch(mode=0o600)
        else:
            print("No setup link issued. An existing account may already have completed setup.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--state-dir", type=Path, default=Path("/var/lib/fleet"))
    parser.add_argument("--admin-user")
    parser.add_argument("--ssh-key", help="Existing local SSH public-key/authorized_keys file")
    parser.add_argument("--account-setup", action="store_true", help="Offer another first-account setup link")
    parser.add_argument("--dry-run", action="store_true", help="Describe phases; do not inspect or change any host")
    args = parser.parse_args()
    if args.dry_run:
        print("\n".join(f"{index}. {phase}" for index, phase in enumerate(PHASES, 1)))
        return
    try:
        check_host()
        os.umask(0o077)
        os.environ["NIX_CONFIG"] = (
            os.environ.get("NIX_CONFIG", "") + "\nextra-experimental-features = nix-command flakes\n"
        )
        state = args.state_dir.resolve()
        private_directory(state)
        # Only one operator may bootstrap this host at a time.
        import fcntl
        with (state / "bootstrap.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            source = snapshot(args.source.resolve(), state)
            private = prepare_private(source, state, args)
            print("Private inventory/configuration preserved. Review the plan before approving changes.")
            converge(source, state, private, account_setup=args.account_setup)
            record_current(source, state)
    except (OSError, ValueError, RuntimeError, KeyError, EOFError) as error:
        parser.exit(1, f"fleet bootstrap: {error}\n")


if __name__ == "__main__":
    main()
