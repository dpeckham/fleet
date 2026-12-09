# macOS / Lima

macOS keeps its existing OS. Fleet manages isolated Linux service VMs with Lima;
it does not reinstall macOS or install agent harnesses into guests.

Run `mise install` and `mise run setup` in a public checkout on the Mac. Register
the machine and a VM:

```sh
fleet host add mac --backend lima
fleet vm add service --host mac
fleet vm create service
fleet vm shell service
```

`infra/lima/service.yaml` defines the base VM. Creation enforces `--plain` and
`--mount-none`: no host mounts, automatic port forwarding, or SSH agent forwarding.
The Debian image definitions come from the pinned Lima toolchain. Additional
services and narrowly scoped network access are separate deployment decisions.

Definitions are saved in ignored, mode-0600 `fleet.toml`, or the external file
selected by `FLEET_CONFIG`. An absolute private template path is supported for
machine-specific settings; do not commit it.

```sh
fleet vm stop service
fleet vm start service
fleet vm add service --host mac --autostart login
fleet vm create service
```

Autostart may be `none`, `login`, or `boot`. Boot registration needs existing
noninteractive sudo and runs the VM as the original Mac user, not root.
`fleet vm destroy service` explicitly confirms deletion of that VM and its data.
No command checks out code or starts/stops application agents.

For a remote Mac, install the pinned Lima runtime there first, configure Remote
Login with the [SSH policy](ssh.md), and verify the host identity out of band:

```sh
fleet host add mac --backend lima --ssh operator@host.example
```

Registration does not alter SSH or enroll the host in Tailscale. Apple's OpenSSH
offers Ed25519 signatures and the hybrid key exchanges, and has no final ML-DSA
signatures. A remote Mac is reached with Ed25519 over a hybrid key exchange from
the policy. Verify that host key out of band before the first fleet command.

Old `[repo.*]` inventory and agent-pool commands are intentionally unsupported.
Keep a private backup and replace that configuration with `[host.*]` and `[vm.*]`
definitions from `fleet.toml.example`. Existing VM disks are not migrated,
reset, or deleted by this cleanup.

Orca deployment on macOS is not implemented yet.
