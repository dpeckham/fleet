# Fleet working rules

- Fleet supports Linux **and macOS**. Preserve Lima infrastructure support.
- NixOS owns the NixOS host and the Orca guest. Ubuntu hosts are provisioned by
  `scripts/ubuntu_provision.py` from `services/ubuntu/release.json`. OpenTofu owns
  Incus resources on both. Do not manage the same resource through NixOS preseed,
  the Ubuntu provisioner, and OpenTofu.
- Hardware inventory, serials, disk identifiers, real hostnames/IPs, SSH identities,
  private host modules, tfvars, state and saved plans must never enter Git.
  Use an external private directory or ignored `private/`. Inspect proposed Git
  changes before staging; `.gitignore` is not a secret scanner.
- Nix expressions and the Nix store are not secret storage. Application secrets
  are generated/injected at runtime and backed up privately.
- Never install an OS, partition/format disks, apply an infrastructure plan,
  destroy/replace an instance, or run hardware discovery on a live remote host
  without explicit authorization for that operation.
- Application/coding agents must not receive the host's Incus socket, OpenTofu
  state, management credentials, or broad filesystem mounts.
- Bot/workflow definitions belong in `dave-bots`; bookkeeping MCP code belongs
  in its existing application repository. This repo deploys those applications.
- Pin upstream source, provider versions and application images. No `curl | sh`,
  automatic upstream installers or moving `latest` images in active services.
- Host SSH is non-root and public-key-only. For now, user and host signatures
  are `ssh-ed25519` and final `ssh-mldsa44-ed25519`. Both are accepted.
  `ssh-ed25519` can be removed later, once every managed host and client has
  OpenSSH 10.6p2 or newer. `services/ssh/policy.json` is the single list.
  Key exchange prefers the hybrid post-quantum algorithms in that file where
  the client and server support them. `ed25519-sk`, RSA, and ECDSA keys are
  not accepted, and the policy does not enable weak ciphers or MACs.
- Use mise for local development tooling; NixOS declares deployed OS packages.
- Validate with `mise run test`, `mise run infra:validate`, and NixOS derivation
  evaluation on a Nix-capable machine.
  Distinguish static/mocked validation from actual image builds and hardware boots.
