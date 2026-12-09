# fleet

Infrastructure for Linux and macOS hosts. Hardware inventory and machine-specific
configuration are private and must never be checked into Git.

## Declarative Linux hosts

The Linux path uses **NixOS + Incus + OpenTofu**, with an [Orca](https://orca.dev)
server in an isolated NixOS VM. NixOS owns OS configuration; OpenTofu owns Incus
resource lifecycle. Orca's terminals and coding agents run inside that VM, with no
host-management access.

- [Architecture and cross-platform ownership](docs/architecture.md)
- [macOS / Lima](docs/macos.md)
- [SSH policy and key enrollment](docs/ssh.md)
- [Updates, private state, backups and recovery](docs/operations.md)
- [Factory identity and secrets](docs/factory.md)

Real hardware modules, addresses, keys, tfvars, plans and state belong outside the
checkout or in ignored `private/`. Linux resource lifecycle is managed only by
OpenTofu; the operator CLI manages Lima VMs on macOS.

## Install the Linux host OS

Install NixOS normally from its official ISO, then reboot into the installed OS.
The initial target is **x86_64 AMD/UEFI**, with AMD SVM enabled, wired DHCP
networking, an EFI partition mounted at `/boot`, and a normal administrator account. LUKS-encrypted root is
recommended. macOS hosts keep macOS and use Lima.

Then, **from the host console**, run one command:

```sh
sudo nix --extra-experimental-features 'nix-command flakes' \
  run github:dpeckham/fleet#bootstrap
```

Use `github:dpeckham/fleet/<reviewed-commit>#bootstrap` to select an exact fleet
revision. The GitHub form requires that revision to have been committed and
published; from a public-only development checkout, use `path:.#bootstrap`.
Do not use `path:.` if the checkout contains ignored private files: path flakes
can copy ignored files into the local Nix store.

Bootstrap handles hardware discovery, private machine configuration, host
activation, Orca image build, OpenTofu provisioning, Tailscale enrollment and a
server check. It reuses your installed admin account and SSH authorized keys when
possible; otherwise it asks for the username and a pasted public key or key file.
For now the key must be `ssh-ed25519`, or final `ssh-mldsa44-ed25519` generated
with OpenSSH 10.6p2+. Both are accepted. `ed25519-sk`, RSA and ECDSA keys are
not accepted; experimental `ssh-mldsa44-ed25519@openssh.com` keys are
incompatible. See [SSH setup](docs/ssh.md). `ssh-ed25519` can be required away
again once every managed host and client has OpenSSH 10.6p2 or newer.

**One command does not mean silent authorization.** Review the host activation
and infrastructure plan before approving. Complete the host and guest Tailscale
sign-ins when requested, and restrict access through your tailnet grants.
Bootstrap closes LAN SSH; use the console so this cannot strand the setup session.
No OS installation, disk partitioning or formatting occurs.

Hardware/configuration, secrets and state remain under private `/var/lib/fleet`;
they are never written into the public repository. Reruns preserve existing
configuration and secrets, reconcile infrastructure, and request separate approval
before updating an existing guest. Bootstrap ends by printing the command that
issues a pairing link for the Orca desktop app; it never issues one itself.

Preview the workflow without inspecting or changing a machine:

```sh
nix --extra-experimental-features 'nix-command flakes' \
  run github:dpeckham/fleet#bootstrap -- --dry-run
```

## Ubuntu 26.04 host

Ubuntu 26.04 LTS is an alternative to the NixOS host above. The NixOS bootstrap is
unchanged. Docker Sandboxes need KVM on the host, and Docker supports them on
Ubuntu 24.04 and newer; this repo pins the release in `services/ubuntu/release.json`.

Private install settings (hostname, disk, SSH public keys, Tailscale auth key,
factory credential) stay in a mode-0600 file under `private/` or outside the
checkout. From a development checkout:

```sh
mise trust && mise run setup
fleet ubuntu autoinstall --settings private/ubuntu/host.toml --media
fleet host add server --backend incus --os ubuntu --ssh operator@host.example
fleet ubuntu provision --settings private/ubuntu/host.toml --host server
```

The autoinstall command only writes files. Provisioning an installed host is
rerunnable. It installs Incus, KVM, `docker-sbx`, Tailscale, and the factory
checkout. It does not partition disks or apply OpenTofu. Before a wipe,
`fleet deprovision <host>` is the read-only check that uncommitted work is not
left only on that machine. The runbook starts with it. The rest of the
wipe-and-rebuild steps, the factory credential, and what this release's OpenSSH
supports are in [the Ubuntu runbook](docs/ubuntu.md). The factory's own identity
(a 1Password vault and two GitHub Apps) is in [Factory identity and secrets](docs/factory.md).

## Operator CLI and macOS VMs

```sh
mise trust && mise run setup
ln -s "$PWD/bin/fleet" ~/.local/bin/fleet     # or use it from this directory via mise

eval "$(fleet completion zsh)"                # optional, after compinit
```

`fleet.toml` is a private host/VM inventory, not an application or agent registry.
It is ignored by Git and written with mode `0600`. Use `FLEET_CONFIG` for an
external location. See `fleet.toml.example`.

```sh
fleet host add mac --backend lima
fleet vm add service --host mac
fleet vm create service
fleet status
fleet deprovision server
fleet vm shell service
fleet vm stop service
```

`fleet deprovision <host>` reads git repositories on that host and, unless
`--no-incus` is set, in running Incus instances. It exits 0 only when it prints
`Clean to proceed.`

Host registration changes only inventory. Lima VMs have no host mounts, forwarded
SSH agent, repository checkout, or implicit agent installation. Remote access
requires preconfigured, verified SSH; fleet does not weaken host-key checking.
Orca deployment on macOS is not implemented yet.

## Tests

```sh
mise run test
mise run infra:validate
mise run lima:validate
```

Validation does not apply plans or change real hosts.
