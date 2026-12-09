# Operations

## Normal workflow

After the initial ISO installation, run the README's bootstrap command on the
host. Rerun it with the reviewed fleet revision to reconcile changes. It requests
approval before host activation, infrastructure apply, or an existing guest
upgrade. Existing private settings are preserved, not regenerated on every run.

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
sudo incus --project fleet-services exec orca -- fleet-orca check
sudo incus --project fleet-services exec orca -- fleet-orca cli status
sudo incus --project fleet-services exec orca -- journalctl _UID=1000 --since today
```

`check` requires the server's service to be active and its port to accept a
connection. It does not prove that a client can pair or that any agent works.
`fleet-orca cli <arguments>` runs Orca's own CLI (`orca-ide`) as the `orca` user.

The guest has no SSH server. Open a shell as the `orca` user, which is the user
terminals and agents run as:

```sh
sudo incus --project fleet-services exec orca -- fleet-orca shell
```

`incus exec` gives commands a bare environment; `fleet-orca shell` and
`fleet-orca cli` use a login shell so they see what the server sees.

## Pair a client

```sh
sudo incus --project fleet-services exec orca -- fleet-orca cli pair --address <guest tailnet name>
```

This prints an `orca://pair?...` link for the desktop app (Settings → Remote Orca
Servers → Add Server). The link grants access to the whole server, including
terminals: treat it as a password and keep it out of recordings and logs. An
unused link is reused until `--rotate` replaces it. List and revoke access with
`fleet-orca cli pair devices` and `fleet-orca cli pair revoke <id>`.

## Coding agents

`services/orca/agents.toml` lists the agent CLIs every Orca guest provides, each
pinned to a version. The guest reads it as mise's system configuration and installs
the tools for the `orca` user when its session starts and after each update. Orca
finds them through mise's shims.

```sh
sudo incus --project fleet-services exec orca -- fleet-orca agents
```

installs anything missing and lists what the user gets. To change a version, edit
the file and update the guest. For Antigravity (`agy`), which has no package
registry, take the version, URL and SHA-512 from the release manifest that Google's
installer reads:

```sh
curl -fsSL https://antigravity-cli-auto-updater-974169037036.us-central1.run.app/manifests/linux_amd64.json
```

Fleet installs agents; it does not sign them in. Each agent is signed in once, by
a person, in a terminal on the guest, and keeps its credentials in the `orca`
user's home. An agent that updates itself moves past its pin until the next
install. `mise use -g <agent>@<version>` in the guest overrides the pinned version
for that user. Whatever runs there has the `orca` user's permissions and the
guest's network access.

## Give the guest access to a repository

From a computer with the GitHub CLI signed in as the repository's owner:

```sh
ssh <host> sudo incus --project fleet-services exec orca -- fleet-orca deploy-key <owner>/<repository> |
  gh repo deploy-key add - --repo <owner>/<repository> --allow-write --title "orca guest"
```

The first half creates a key for that one repository in the `orca` user's home,
if there is none yet, and prints its public half. The second registers it on
GitHub as a deploy key that may push. The private key never leaves the guest and
has no passphrase, so anything running as `orca` can use it; its reach is that one
repository. Afterwards the repository's ordinary GitHub URLs work in the guest.

A deploy key is Git only: it cannot open pull requests or read issues. Remove
access by deleting the key in the repository's settings on GitHub. Running the
command again prints the same key; it does not create another.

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

## Update Orca / its guest OS

Updates are reviewed dependency changes, not automatic upstream installers.

1. Update the nixpkgs pin and lock for OS/security fixes as appropriate.
2. Select an Orca release. In `services/orca/upstream.json`, set `version` and the
   SRI form of the SHA-256 that the release publishes for
   `orca-server-linux-x64.tar.gz` in `orca-server-sha256sums.txt`. Read the release
   notes; Orca releases frequently.
3. Run the validation suite. Take a restorable off-host backup before updating.
4. Rerun the bootstrap with the reviewed revision. It rebuilds and switches the
   host, then asks before updating the guest. The guest step alone is:

```sh
sudo fleet-orca-update --apply
```

This copies the Nix closure through `incus exec`, sets the guest's NixOS system
profile and activates it in place. It restarts the Orca server only when the
server's own definition changed, and installs any newly declared agents. Open
terminals belong to Orca's terminal daemon and survive a server restart;
repositories, pairings and agent sign-ins stay in the `orca` user's home.
Image changes do not trigger replacement of the VM in OpenTofu; the stored image
is only for future installations. Changes to CPU/memory/disk/network go through
an OpenTofu plan; some changes require a maintenance restart.
Guest kernel/bootloader changes require an explicitly scheduled guest reboot.

Orca's files are deployed unmodified in the read-only Nix store, so Orca cannot
update itself in place: a new version arrives only through the pin. At each start
it logs one `refused stop request ... EROFS` line for the same reason; that line
is expected.

## Backups and recovery

Before using real accounts/data, select an encrypted off-host backup destination
and perform a restore drill. That destination is intentionally not invented here.

Back up:

- Private host modules, hardware reports and any LUKS recovery material.
- OpenTofu state and state backups, privately saved plans if retained.
- The entire Orca guest. `/home/orca` holds repositories, pairings, the key that
  seals stored credentials, and agent sign-ins.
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

On a Nix-capable machine, evaluate the public example without private inputs:

```sh
nix eval --raw path:.#checks.x86_64-linux.configuration.drvPath
```

That forces NixOS assertions and derivation evaluation, **not** an actual AMD
image build or boot. `nix build path:.#checks.x86_64-linux.orca-server` fetches the
pinned Orca release and checks it is the pinned version. Only the guest itself
proves the server starts: build the image on x86_64 Linux and run `fleet-orca
check` in the VM before calling the deployment operational.
