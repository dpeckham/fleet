# Fleet architecture

Fleet manages infrastructure across Linux and macOS. Bot definitions and workflows
belong in `dave-bots`; bookkeeping and its future MCP belong in their application
repositories.

## Ownership

| Layer | Linux path | macOS path |
| --- | --- | --- |
| Host OS | NixOS configuration | Existing macOS; not replaced by NixOS |
| Guest lifecycle | Incus + OpenTofu | Lima VM definitions + operator CLI |
| Application configuration | NixOS guest + pinned Compose | Not yet implemented |
| Bot behavior | `dave-bots` | `dave-bots` |

The CLI owns private inventory, read-only instance status, and Lima VM lifecycle.
It does not configure Linux hosts, check out application repos, install agents,
or manage agent processes. OpenTofu is the only Incus resource owner.

## Initial Linux deployment

```text
Linux hardware
└── NixOS host
    ├── Incus daemon (local Unix socket; no network management API)
    ├── OpenTofu-owned pool, private bridge, project and profile
    └── Rakazo NixOS VM
        ├── Docker Compose: web, API, worker, migrations and PostgreSQL
        ├── HTTPS access through the guest's own Tailscale identity
        └── No bot computers or host-management credentials
```

Install NixOS from its ISO first, then run the flake's `bootstrap` app on the host.
It discovers hardware privately, prepares configuration, activates NixOS, builds
the guest image, and orchestrates OpenTofu and access setup. Host activation,
infrastructure apply and in-place guest upgrades each require approval.
NixOS does not preseed the same Incus resources OpenTofu owns.

Start with a 4-vCPU, 12-GiB, 100-GiB sparse VM. These are adjustable workload
defaults, not checked-in hardware inventory. Leave capacity for the host, page
cache and a later isolated coding VM. Disk capacity and actual CPU topology must
be discovered privately, not guessed from the machine's product name.

The NixOS guest keeps OS provisioning declarative and avoids apt/cloud-init drift.
It reuses Rakazo's upstream Compose file, pinned by commit and content hash, with a
small overlay pinning application images by digest. It disables computer services,
open registration, stdio MCP, and computer-provider settings. The disabled
supervisor's Docker socket is never exposed to a running application service.

## Trust boundaries

- Only the human operator administers the host and runs OpenTofu.
- Incus is root-equivalent infrastructure authority. No application guest gets
  its socket, client keys or host filesystem mounts.
- Guest administration uses `incus exec`; guest SSH is disabled.
- Host SSH accepts only the declared non-root administrator and hybrid
  post-quantum key exchange. Authentication and host signatures are final hybrid
  ML-DSA/Ed25519 or, as an interim for Apple's OpenSSH, Ed25519. Password
  authentication and classical key exchange are disabled.
- Rakazo binds HTTP/API to guest loopback. Tailscale Serve is private HTTPS,
  not Funnel. Tailnet grants must restrict who can reach the host and app.
- The bridge is NATed, not a LAN bridge. Host SSH is allowed only on explicitly
  configured management interfaces. Never trust the entire guest bridge.
- **NAT is not egress isolation.** This slice does not claim application egress
  allowlisting or safe arbitrary code execution. The coding VM needs its own
  network rules and permission tests before an agent gets execution authority.
- Rakazo accounts/spaces govern ordinary users, not privacy from the host operator.
- VM creation and guest-agent readiness do not imply application health. Check
  Compose health and the HTTP endpoint independently.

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

Rakazo generates its encryption/auth/database secrets at runtime in a private
guest directory. Never rotate these just to rebuild an OS. Guest image replacement
is blocked by OpenTofu's `prevent_destroy`; image changes are ignored for an
existing VM. OS/application updates are explicit in-place operations.

## Next slice

Provision a separate coding VM, establish GitHub-scoped credentials and network
boundaries, then connect a coding harness to Rakazo. That is not implemented here.
BeanCounter and its Finance MCP follow in the application repositories.

A future FleetBot can inspect inventory and propose provisioning through a narrow
operator service built on these workflows. It must not inherit the bootstrap
command's root authority or receive unrestricted Incus/OpenTofu access.

A separate future SecurityBot reviews the fleet against declared security intent:
effective permissions, identities, isolation, data routing, drift and audit
coverage. It is read-only by default and independent of FleetBot's provisioning
role. Findings distinguish verified controls, violations and unknowns. Automated
revocation or remediation requires separately authorized execution controls; the
bot is not itself the security boundary or a guarantee of compliance.
