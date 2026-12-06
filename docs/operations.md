# Operations

## Normal workflow

After the initial ISO installation, run the README's bootstrap command on the
host. Rerun it with the reviewed fleet revision to reconcile changes. It requests
approval before host activation, infrastructure apply, or an existing guest
upgrade. Existing private settings are preserved, not regenerated on every run.
Use `--account-setup` to request another setup link if the first expired.

Bootstrap keeps public source snapshots under `/var/lib/fleet/releases` and points
`/var/lib/fleet/current` at the last successful one. Its OpenTofu working directory
is separate from those snapshots so provider caches cannot change Nix's source
content address. Hardware modules/settings and saved plans live in
`/var/lib/fleet/private`; infrastructure state lives in `/var/lib/fleet/tofu`.

The commands below are manual inspection/recovery tools, not required bring-up
steps. Use the public snapshot at `/var/lib/fleet/current`.

## Manual operation and recovery

Run the Linux commands on the NixOS host as an operator, not inside an agent.
Keep private configuration/state under
`/var/lib/fleet`. Use restrictive permissions (`0700` directories, `0600` files)
and encrypted off-host backups. See [macOS operations](macos.md) for Lima.

## Inspect

```sh
sudo incus --project fleet-services list
sudo incus --project fleet-services exec rakazo -- fleet-rakazo status
sudo incus --project fleet-services exec rakazo -- fleet-rakazo check
sudo incus --project fleet-services exec rakazo -- journalctl -u rakazo --since today
```

`status` does not prove health. `check` requires the expected services, healthy
database/API/worker, successful one-shot jobs, and reachable HTTP endpoints.
Local health checks do not verify phone
access, authorization boundaries or notification delivery.

`fleet-rakazo first-account` prints the upstream short-lived setup credential.
Do not save it in terminal recordings or public logs. Registration remains
disabled. Set up additional users using the pinned release's account-admission
documentation; do not temporarily open unbounded signup.

## Rebuild the host

From `/var/lib/fleet/current`, after reviewing the configuration and private hardware module:

```sh
sudo env FLEET_PRIVATE_DIR=/var/lib/fleet/private \
  nixos-rebuild build --impure --flake path:.#host
sudo env FLEET_PRIVATE_DIR=/var/lib/fleet/private \
  nixos-rebuild switch --impure --flake path:.#host
```

Do not install the `check-host` evaluation fixture. Do not upload this machine's configuration
or closures to a public cache.

## Update Rakazo / its guest OS

Updates are reviewed dependency changes, not automatic upstream installers.

1. Update the nixpkgs pin and lock for OS/security fixes as appropriate.
2. Select a Rakazo release. Update `services/rakazo/upstream.json` with its exact
   source commit, Compose SHA-256 SRI hash, and app manifest digest.
3. Update the four app image references in `compose.override.yaml`. Review the new
   upstream Compose file and release notes for migrations and configuration changes.
4. Run the validation suite. Take a restorable off-host backup before updating.
5. Rebuild/switch the host, then explicitly run:

```sh
sudo fleet-rakazo-update --apply
```

This copies the Nix closure through `incus exec`, sets the guest's NixOS system
profile and activates it in place. Application secrets and Docker volumes remain.
Image changes do not trigger replacement of the VM in OpenTofu. Rebuild the image
for future installations separately. Changes to CPU/memory/disk/network go through
an OpenTofu plan; some changes require a maintenance restart.
Guest kernel/bootloader changes require an explicitly scheduled guest reboot.

**NixOS rollback does not roll back a database migration.** Restore a compatible
application/database backup when required; do not blindly downgrade images.
The local guest encryption key is required to decrypt restored application data.

## Backups and recovery

Before using real accounts/data, select an encrypted off-host backup destination
and perform a restore drill. That destination is intentionally not invented here.

Back up:

- Private host modules, hardware reports and any LUKS recovery material.
- OpenTofu state and state backups, privately saved plans if retained.
- The entire Rakazo guest, including `/var/lib/rakazo` and Docker volumes.
- Guest Tailscale state, handled as an identity credential.

For a consistent initial full-VM backup, stop the guest cleanly, export it with
`incus export`, restart it, then encrypt and transfer the export off-host. A raw
export contains secrets and is not protected by the host's disk encryption once
copied elsewhere. Make the temporary destination private and do not put it in the
checkout. A snapshot alone, on the same disk, is not a backup.

Restore into a separately named test VM/project with its network disconnected.
Never bring up two copies of the same Tailscale identity. Verify that auth,
encrypted content and representative state survive before reconnecting anything.
Import existing infrastructure into OpenTofu instead of applying an empty state
against the same names; inspect the plan for replacement before proceeding.

## Validation commands

```sh
mise install
mise run setup
mise run test
mise run infra:validate
```

On a Nix-capable machine, `mise run infra:compose` verifies the downloaded upstream
Compose hash and its actual merged configuration (services, mounts, ports,
digests and execution restrictions) without starting a Docker daemon.

On a Nix-capable machine, evaluate the public example without private inputs:

```sh
nix eval --raw path:.#checks.x86_64-linux.configuration.drvPath
```

That forces NixOS assertions and derivation evaluation, **not** an actual AMD
image build or boot. Build the guest image on x86_64 Linux and verify actual
hardware/device behavior before calling the target deployment operational.
