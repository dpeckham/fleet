# Fleet architecture

Fleet manages infrastructure across Linux and macOS. Bot definitions and workflows
belong in `dave-bots`; bookkeeping and its future MCP belong in their application
repositories.

## Ownership

| Layer | Linux path | macOS path |
| --- | --- | --- |
| Host OS | NixOS configuration | Existing macOS; not replaced by NixOS |
| Guest lifecycle | Incus + OpenTofu | Lima VM definitions + operator CLI |
| Application configuration | NixOS guest + pinned Orca release | Not yet implemented |
| Bot behavior | `dave-bots` | `dave-bots` |

The CLI owns private inventory, read-only instance status, a read-only
deprovision check, Lima VM lifecycle, and the Ubuntu host provisioner. It does not configure NixOS hosts (that is the
bootstrap app) or apply OpenTofu. The Ubuntu provisioner checks out one
configured factory repository and runs its installer; it does not manage agent
processes. OpenTofu is the only Incus resource owner on both NixOS and Ubuntu
hosts.

## Initial Linux deployment

```text
Linux hardware
└── NixOS host
    ├── Incus daemon (local Unix socket; no network management API)
    ├── OpenTofu-owned pool, private bridge, project and profile
    └── Orca NixOS VM
        ├── Orca server in the unprivileged orca user's systemd session
        ├── Reachable only through the guest's own Tailscale identity
        └── No sudo, SSH server or host-management credentials
```

Install NixOS from its ISO first, then run the flake's `bootstrap` app on the host.
It discovers hardware privately, prepares configuration, activates NixOS, builds
the guest image, and orchestrates OpenTofu and access setup. Host activation,
infrastructure apply and in-place guest upgrades each require approval.
NixOS does not preseed the same Incus resources OpenTofu owns.

The VM starts deliberately small: 2 vCPUs, 2 GiB and a 20-GiB sparse disk. That
fits the Orca server and light agent work; agents and their builds, not the server,
set the real need. These are adjustable workload defaults in the private tfvars,
not checked-in hardware inventory. Raise them there; the VM picks up a new size
at its next restart. The guest adds compressed swap and caps each Orca terminal
at half of the guest's memory, whatever its size, so one runaway build does not
take the VM down.

The NixOS guest keeps OS provisioning declarative and avoids apt/cloud-init drift.
The Orca server is the upstream release tarball, pinned by version and content hash
in `services/orca/upstream.json`. Orca fingerprints its own files and refuses to
start if they differ from the release, so the package ships them unmodified and the
guest enables `nix-ld` to give its bundled Node the conventional Linux loader. The
same loader lets tools that agents download run. The service is Orca's own
per-user unit (`orca serve --supervise`), declared in Nix instead of generated,
with telemetry disabled. The guest also provides `mise` for each project's
toolchain, with its shims on the login `PATH` so that the server, and the
commands agents run without an interactive shell, find those tools.

## Ubuntu host

Ubuntu 26.04 LTS can replace the NixOS host when the machine has to run Docker
Sandboxes against the host's KVM device. The guest model does not change: side
projects run as Incus containers or VMs, and OpenTofu remains the only tool that
creates Incus pools, networks, projects, and instances. The Ubuntu provisioner
installs the Incus daemon and does not preseed those resources.

`services/ubuntu/release.json` is the release pin (version, codename, ISO
checksum, apt repository suites, and the OpenTofu package). Changing Ubuntu
release means editing that file, not scattering version strings through the
provisioner. The NixOS path does not read it.

Host-specific values stay in a mode-0600 settings file. Generated autoinstall
media contains the Tailscale auth key and is written under `private/` or outside
the checkout. See [the Ubuntu runbook](ubuntu.md).

## Trust boundaries

- Only the human operator administers the host and runs OpenTofu.
- Incus is root-equivalent infrastructure authority. No application guest gets
  its socket, client keys or host filesystem mounts.
- Guest administration uses `incus exec`; guest SSH is disabled.
- Host SSH accepts only the declared non-root administrator and public-key
  authentication. For now, authentication and host signatures are final hybrid
  ML-DSA/Ed25519 and Ed25519. Key exchange prefers the hybrid algorithms in
  `services/ssh/policy.json` where the client and server support them. Password
  authentication is disabled. Ed25519 can leave the policy again once every
  managed host and client has OpenSSH 10.6p2 or newer.
- Orca does not sandbox what it runs: terminals and agents have the `orca`
  user's full permissions, and a paired client can open terminals. The VM is the
  boundary. That user has no sudo and no route to root.
- The Orca port is open on the guest's Tailscale interface only, and Orca itself
  refuses public addresses. Tailnet grants must restrict who can reach the host
  and the guest. A pairing link is a credential for the whole server.
- The bridge is NATed, not a LAN bridge. Host SSH is allowed only on explicitly
  configured management interfaces. Never trust the entire guest bridge.
- **NAT is not egress isolation.** The guest can reach the internet, the LAN
  behind the host, and whatever the tailnet grants allow. This slice does not
  claim egress allowlisting or safe arbitrary code execution. Add network rules
  and scoped credentials before signing agents in to accounts that matter.
- Nothing in the guest is private from the host operator.
- VM creation and guest-agent readiness do not imply the server is up. Check it
  independently with `fleet-orca check`.

## Configuration, secrets and state

Public: reusable modules, dependency locks, image references, test fixtures.

Private: hardware reports, generated hardware configuration, hostnames, addresses,
SSH identities, actual capacity allocations, OpenTofu state/plans and application
secrets. Keep these outside Git, preferably outside the checkout entirely.

Machine-specific Nix settings are imported with `FLEET_PRIVATE_DIR` and `--impure`.
They are **not** flake inputs. Nonetheless, evaluated configuration and copied
hardware modules can appear in the local Nix store: never put passwords, private
keys or API credentials in Nix expressions. Do not upload machine-specific
closures to public caches.

Orca generates its pairing identity and credential-sealing key at first start, in
the `orca` user's home, and agent sign-ins are stored there too. Guest image
replacement is blocked by OpenTofu's `prevent_destroy`; image changes are ignored
for an existing VM. OS and Orca updates are explicit in-place operations.

## Next slice

The Orca VM is the coding VM, but agents are not set up in it: no agent CLI is
installed or signed in. Before that, establish GitHub-scoped credentials and
egress boundaries for the guest. That is not implemented here. BeanCounter and
its Finance MCP follow in the application repositories.

A future FleetBot can inspect inventory and propose provisioning through a narrow
operator service built on these workflows. It must not inherit the bootstrap
command's root authority or receive unrestricted Incus/OpenTofu access.

A separate future SecurityBot reviews the fleet against declared security intent:
effective permissions, identities, isolation, data routing, drift and audit
coverage. It is read-only by default and independent of FleetBot's provisioning
role. Findings distinguish verified controls, violations and unknowns. Automated
revocation or remediation requires separately authorized execution controls; the
bot is not itself the security boundary or a guarantee of compliance.
