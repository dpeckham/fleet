# Ubuntu host

Ubuntu 26.04 LTS is an alternative to the NixOS host. Use it when the machine
must run [Docker Sandboxes](https://docs.docker.com/ai/sandboxes/install/)
(`sbx`) against KVM on the host. Docker documents that support for Ubuntu 24.04
and newer, and publishes packages for this release. The NixOS bootstrap,
modules, and OpenTofu Incus resources are unchanged.

The release pin is [`services/ubuntu/release.json`](../services/ubuntu/release.json):
Ubuntu version and codename, the live-server ISO URL and SHA-256, apt
repository suites, the OpenSSH version, package names, and the OpenTofu `.deb`
checksum. The provisioner and the autoinstall renderer read that file. To move
to another Ubuntu LTS, edit the pin (version, codename, ISO, both apt suites,
Tailscale key URL, architecture, and the OpenSSH version) and rerun `mise run test`.
Do not scatter those values through the scripts.

## Why a Python provisioner

`scripts/ubuntu_provision.py` is the host-side step, in the same role as
`scripts/bootstrap.py` on NixOS. A fresh Ubuntu server already has Python 3, so
the first provision does not need Ansible or Nix. The script is idempotent:
packages, SSH policy, Tailscale enrollment, and the factory checkout converge
on every run. It does not remember a previous failure by skipping work.

Nix system-manager is a poor fit here. The reason to leave NixOS is `docker-sbx`
and KVM from Ubuntu's kernel, and a second package manager would fight apt.
Ansible would duplicate `fleet.toml` with another inventory. OpenTofu still
owns Incus pools, networks, projects, and instances. The provisioner installs
the Incus daemon and does not preseed those resources, and it does not run
`incus admin init`.

## Private settings

Copy [`ubuntu-host.toml.example`](../ubuntu-host.toml.example) to
`private/ubuntu/<name>.toml` or to a path outside the checkout, then `chmod 600`.
`fleet` rejects a settings file that is group- or world-readable, a symlink, or
stored in the checkout outside `private/`. Relative paths are resolved next to
the settings file. Secret files have the same rules.

The file names the hostname, the administrator, one disk selector (`disk_serial`,
`disk_path`, or `disk_id_path`), the Tailscale auth key file, and exactly one
factory credential. There is no default disk. Optional `luks_passphrase_file`
selects the encrypted LVM layout; without it the matched disk is an unencrypted
`direct` layout. Optional `console_password_file` sets a console password.
Without it the account password is random and discarded: SSH keys and
passwordless sudo work, and a local password login does not.

`fleet.toml` only records how to reach the host (`backend = "incus"`,
`os = "ubuntu"`, address, user). It does not hold the auth key, the disk, or
the factory credential.

### Factory credential

The checkout is `/var/lib/fleet/factory`. `factory_url` defaults to
`https://github.com/dpeckham/factory.git` and `factory_ref` defaults to `main`.
Set `factory_ref` to a commit or tag when you want a reproducible revision.
Re-provision fetches that ref and checks it out detached. If the checkout has
local changes, the run stops and leaves them in place. It then runs
`scripts/install.sh` as root. That script is the factory's own idempotent
installer and is expected to enable its systemd timer.

Prefer a read-only deploy key. On the machine where you keep private settings:

```sh
umask 077
ssh-keygen -t ed25519 -N "" -f private/ubuntu/factory-deploy-key -C "fleet factory read-only"
```

Add `factory-deploy-key.pub` on GitHub as a deploy key for that repository and
leave write access off. Point `factory_deploy_key` at the private file. The key
has no passphrase because provisioning is unattended; its reach is that one
repository. Fleet uses it only through `GIT_SSH_COMMAND` for the duration of
the git commands, with `IdentitiesOnly`, a pinned `UserKnownHostsFile`, and
`StrictHostKeyChecking=yes`. The known host key is
`services/ubuntu/github_known_hosts` (GitHub's published Ed25519 key). If GitHub
rotates it, update that file from GitHub's fingerprint page. Do not keyscan.

The alternative is a fine-grained personal access token with Contents: Read on
that one repository. Put the token alone in a mode-0600 file and set
`factory_token_file`. Do not put the token in the URL. Git reads it through a
credential helper that stays in `/var/lib/fleet/private` and is not written
into the factory checkout's git config.

### Factory configuration

The provisioner owns `/etc/factory/factory.toml` (root:factory, mode 0640),
which lists the factory's GitHub Apps and the repositories it works on. It is
rendered from the host's private settings, so a wipe and rebuild restores it:

```toml
factory_projects = ["owner/repo", "owner/other"]

[factory_apps.coder]
client_id = "Iv23exampleCoderClientId"
private_key = "/etc/factory/github-app-coder.pem"

[factory_apps.reviewer]
client_id = "Iv23exampleReviewerClientId"
private_key = "/etc/factory/github-app-reviewer.pem"
```

Set both `factory_projects` and `factory_apps`, or neither. When neither is
set, provisioning leaves an existing `/etc/factory/factory.toml` alone. The
file is written atomically after the factory checkout is installed, and a
rerun rewrites it only when the content, owner, or mode differs. A hand edit
on the host is replaced on the next run, so change the private settings
instead.

The GitHub App private keys (`private_key` above) are not in fleet and are not
copied by provisioning. Put them on the host yourself, root:factory and
readable by the factory group, at the paths the settings name. They are
expected to exist before the factory runs.

To see what would be written without contacting or changing a host:

```sh
fleet ubuntu factory-config --settings private/ubuntu/host.toml
```

On the host, the bundled provisioner prints the same file with
`python3 ubuntu_provision.py --settings settings.json --render-factory-config`.
Neither writes anything.

## Wipe and rebuild

Back up first. [Operations](operations.md) lists the NixOS host's private
modules, OpenTofu state, the Orca guest, and Tailscale identity. This sequence
erases the disk it is pointed at. It does not migrate NixOS state.

`fleet deprovision` is not that backup. It is the read-only check for work that
exists only as uncommitted files, unpushed commits, local branches, or stashes.
It does not fetch, commit, reset, stash, or delete. Do not wipe the disk unless
it prints `Clean to proceed.`

1. On a machine with this checkout, run `mise trust && mise run setup`.
   Register the host you are about to wipe if it is not in `fleet.toml` yet,
   then scan it while it is still reachable:

   ```sh
   fleet host add server --backend incus --os nixos --ssh operator@host.example
   fleet deprovision server
   ```

   The command uses the inventory identity and `StrictHostKeyChecking=yes`, the
   same connection as `fleet status`. It searches the administrator's home for
   git repositories, and it treats `~/code`, `~/src`, `~/projects`, `~/work`,
   `~/dev`, and `~/repos` as project directories. It also searches
   `/var/lib/fleet/factory` (the factory checkout) and any other git repository
   under `/var/lib/fleet`. Add further directories with the host's
   `search_roots` or with repeated `--root` options. Paths are on the host.
   `~/` is that SSH user's home.

   A non-git directory is reported only when it sits in one of those project
   directories and has a project manifest at its top (`pyproject.toml`,
   `package.json`, `Cargo.toml`, `go.mod`, `flake.nix`, `Makefile`, and the
   others named in `scripts/deprovision_scan.sh`). Notes, downloads, cache
   directories, and the generated snapshots under `/var/lib/fleet` are not
   reported as projects. Directory symlinks are not followed. Private state
   and OpenTofu state still have to be backed up from the list above; this
   check does not copy them.

   Running Incus instances in the host's inventory project are scanned the same
   way. `incus exec` runs as root, read-only, so a repository owned by `orca`
   is still read. Stopped instances are named and block `Clean to proceed.`
   because their disks are not mounted. `--no-incus` skips instances after you
   have inspected them another way. `--json` prints one document. The process
   exits nonzero when anything needs attention. Remote-tracking refs are local;
   the command does not fetch, so a push that this clone has not seen still
   looks unpushed.

2. Create the mode-0600 settings file. Set the hostname you want (a single DNS
   label). On the machine you are wiping, `lsblk -o NAME,SERIAL,SIZE,MODEL,TRAN`
   and copy the install disk's serial into `disk_serial`. Confirm the serial.
   A wrong value makes the installer fail closed rather than pick another disk,
   but only if the selector matches nothing.
3. Create the administrator public key and the factory credential as above.
   For now either `ssh-ed25519` or final `ssh-mldsa44-ed25519` is accepted.
   This Ubuntu OpenSSH logs in with `ssh-ed25519`, so include an `ssh-ed25519` key.
   Create a short-lived Tailscale auth key and store it in the auth-key
   file. Tailscale SSH is forced off so it cannot bypass the OpenSSH policy.
4. Generate the installer files:

   ```sh
   fleet ubuntu autoinstall --settings private/ubuntu/host.toml --media
   ```

   This writes `user-data`, `meta-data`, `vendor-data`, `BOOT.txt`, and
   `seed.iso` under `private/ubuntu/<hostname>/autoinstall/`. It does not boot
   anything. `user-data` contains the Tailscale auth key.
5. Download the ISO named in `BOOT.txt` and check the SHA-256 printed there
   before writing it. Write the official ISO, unmodified, to one USB drive.
   Write `seed.iso` to a second USB drive. The seed volume label is `CIDATA`.
6. Boot the server from the Ubuntu USB. At the boot menu, edit the kernel line
   and append `autoinstall`. If the installer still asks questions, reboot and
   append `autoinstall ds=nocloud`. Stay at the console for this first boot in
   case the image asks for a confirmation. The installer creates the
   administrator, installs the SSH public keys, disables SSH passwords, and
   reboots.
7. On first boot the generated script installs Tailscale, checks the repository
   signing key's fingerprint against the pin, joins the tailnet with
   `--ssh=false`, and deletes the auth-key file. Passwordless sudo for the
   administrator is installed before that reboot.
8. On the console, print every host-key fingerprint:

   ```sh
   for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -l -f "$key"; done
   ```

   Compare them and add the ones you checked to `known_hosts` yourself. `fleet`
   uses `StrictHostKeyChecking=yes` and will not connect until that entry
   exists. It will not run `ssh-keyscan` or accept a first-use trust.
9. Register the host, then provision it. The address is the name you can
   already reach (the tailnet name, after the join, or a LAN address for this
   one run):

   ```sh
   fleet host add server --backend incus --os ubuntu --ssh operator@host.example
   fleet ubuntu provision --settings private/ubuntu/host.toml --host server
   ```

   Provisioning requires the passwordless sudo from the autoinstall. It
   installs KVM and puts the administrator in the `kvm` group, installs Incus
   and starts it, installs `docker-sbx` from Docker's apt repository (not the
   `get.docker.com` script), installs the pinned OpenTofu package, configures
   sshd, updates the factory checkout, runs `scripts/install.sh`, and then
   drops new SSH connections that are not on `tailscale0`. An SSH session that
   is already open stays up. Run this from the console or from Tailscale if you
   do not want to depend on that.
10. Sign in to Docker as the administrator with `sbx login`. Fleet does not do
    that. Apply Incus resources with OpenTofu only after you have reviewed a
    plan; nothing in this run applies one.
11. Delete the autoinstall directory, the seed USB, and the auth-key file.
    They contain the Tailscale auth key. Revoke a reusable auth key once the
    node is on the tailnet. Later provision runs do not need the key. Installer and cloud-init logs on the host may also have copied
    `user-data`; treat those logs as credentials.

To provision from the console instead of SSH, write a bundle and carry it
across:

```sh
fleet ubuntu provision --settings private/ubuntu/host.toml --bundle private/ubuntu/bundle
```

On the host, as root:

```sh
python3 bundle/ubuntu_provision.py --settings bundle/settings.json
```

`fleet ubuntu provision --dry-run` validates the settings file and prints the
plan. It does not contact a host.

## What a provision run installs

- `qemu-system-x86` (on 26.04 `qemu-kvm` is only a virtual package), and the administrator in group `kvm`.
  `/dev/kvm` must exist (SVM/VT-x enabled). The run stops if it does not.
- `incus` from Ubuntu's archive. The daemon listens on the local Unix socket.
  The administrator is not added to `incus-admin`; use sudo, as on the NixOS
  host. No pool, network, project, profile, or instance is created.
- `docker-sbx` from Docker's `stable` component for this codename, after the
  downloaded signing key's fingerprint is compared with the pin. Docker Engine
  is not requested. If the sandbox package depends on it, apt will pull that
  dependency. The package name is the apt spec in the release pin, so an exact
  version can be set there (`docker-sbx=<version>`) without editing the script.
  Re-provision installs the candidate version of the named packages. It does
  not run a full distribution upgrade.
- Tailscale from Tailscale's repository for this codename, with the same
  fingerprint check. `tailscale up` runs only when the backend is not already
  `Running`, and the auth key is passed in the environment rather than on the
  command line. `--ssh=false` is always set.
- OpenTofu at the version in the release pin (the same version `mise.toml`
  pins), downloaded over HTTPS and checked against the pinned SHA-256.
- OpenSSH, as the intersection of [the SSH policy](ssh.md) with what this
  `sshd` implements. See below.
- The factory checkout and `scripts/install.sh`.
- An nftables table that drops new TCP/22 except on the management interface
  (default `tailscale0`). It does not flush other tables, so Incus can keep its
  own rules. This is narrower than the NixOS host firewall, which defaults to
  deny.

State that is not the factory checkout lives under `/var/lib/fleet/private`
(mode 0700). The same root is what the NixOS bootstrap uses on a NixOS host.
Do not point both at one shared directory across operating systems; a wipe
creates it anew.

## OpenSSH on this release

Details are in [SSH policy](ssh.md). Ubuntu 26.04's OpenSSH 10.2p1 implements
`ssh-ed25519` and the hybrid key exchanges in the fleet policy. It does not
implement final `ssh-mldsa44-ed25519`. For now both signature algorithms are
accepted on this path, the same as on NixOS and macOS. `ssh-mldsa44-ed25519`
can be required again later by removing `ssh-ed25519` from
`services/ssh/policy.json`, once every managed host and client has OpenSSH
10.6p2 or newer.

The first login needs a key this sshd implements, which today is `ssh-ed25519`.
An `ssh-mldsa44-ed25519` public key may be in the same settings file. Autoinstall
installs the keys in `openssh.signatures`. Provisioning asks `sshd -Q` and enables the
intersection with the policy: hybrid key exchange this binary advertises, and
the signature algorithms it advertises. RSA and DSA signatures are not in the
policy. When a later OpenSSH advertises `ssh-mldsa44-ed25519`, the
next provision starts using it. Add that name to `openssh.signatures` in
`services/ubuntu/release.json` so the installer can use it too.

Between the end of autoinstall and the end of the first provision, sshd is still
the distro binary and passwords are already off. Run provision before treating
the host as ready.

## Again later

```sh
fleet ubuntu provision --settings private/ubuntu/host.toml --host server
```

That upgrades the named packages to the current repository candidates, rewrites
sshd policy from a fresh `sshd -Q` intersection, checks out the factory ref,
and runs `scripts/install.sh` again. It does not reformat the disk.

The Tailscale auth key is used once, to join the tailnet. Provisioning a host
that is already on the tailnet does not need it: the key file can be gone, and
`tailscale_auth_key_file` can be left in the settings or removed. If the host
is not connected and there is no key, the run stops before it restricts SSH
and says so. Building install media always needs the key.

## Validation

`mise run test` covers settings parsing, autoinstall rendering, the provision
plan, SSH intersection, factory git invocation, and a shell syntax check of the
generated first-boot script. It does not boot an ISO, partition a disk, or talk
to a real host. Those steps are the wipe-and-rebuild sequence above, done by
the operator on the machine being rebuilt.
