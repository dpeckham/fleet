# Host SSH policy

The NixOS host enforces:

- SSH enabled, accessible only on configured management interfaces.
- A normal administrator account; root SSH login denied.
- Public-key-only authentication; no passwords or keyboard-interactive fallback.
- Final `ssh-mldsa44-ed25519` user authentication and host identity signatures.
- Only the hybrid post-quantum key exchanges in `services/ssh/policy.json`.
- Declared administrator keys, not arbitrary additions to home `authorized_keys`.

OpenSSH **10.6p2 or newer** is required. `ed25519-sk` is hardware-backed Ed25519,
not a post-quantum signature. OpenSSH 10.4/10.5's experimental
`ssh-mldsa44-ed25519@openssh.com` format is incompatible with the final format and
must be regenerated, not renamed.

## Create your administrator key on your own computer

From the fleet checkout:

```sh
mise install
mise exec -- ssh -V
mise exec -- ssh-keygen -t mldsa44-ed25519 -f ~/.ssh/id_mldsa44_ed25519_v106
```

Use a passphrase and a fresh filename. Never overwrite an existing key during a
migration. The `.pub` file must start with `ssh-mldsa44-ed25519` without the vendor
suffix. Only that public file is supplied/pasted into the host bootstrap.
Private keys stay on your computer and are never copied to the host or Git.

The bootstrap validates the public-key type and encoding before activating the
new SSH configuration. On reruns, existing private settings must also satisfy
the policy; stale classical/experimental enrollment fails before activation.
Update those private settings from the console deliberately—no automatic
downgrade or deletion of existing key files.

## Client and host compatibility

`mise exec -- fleet ...` uses the project's managed OpenSSH client. `FLEET_SSH`
may select another executable, but fleet verifies final hybrid-signature support
and forces the policy's algorithms with no classical fallback.

Fleet status is noninteractive. Load a passphrase-protected administrator key
into a compatible agent before querying remote hosts:

```sh
eval "$(mise exec -- ssh-agent -s)"
mise exec -- ssh-add ~/.ssh/fleet_admin
mise exec -- fleet status
```

Use the actual enrolled private-key filename. When `SSH_AUTH_SOCK` is set,
Fleet explicitly uses that agent, overriding an `IdentityAgent` directive that
might otherwise redirect SSH to an unrelated password-manager agent.

The CLI requires an already verified `known_hosts` entry. Verify host fingerprints
out of band, from the host console, before trusting them. Do not disable host-key
checking or blindly trust `ssh-keyscan` output. A host-key migration is an identity
change and must be verified just like first contact.

The NixOS configuration generates a hybrid host key at runtime; it never copies
your client private key to the server. Guest administration uses `incus exec`
instead of SSH.

macOS Remote Login is not configured by fleet. Local Lima management needs no
host SSH, but remote Mac management requires a separately configured compatible
server. Unsupported clients/servers are a visible compatibility failure, not an
exception that silently weakens this policy.

[OpenSSH 10.6 release notes](https://www.openssh.com/txt/release-10.6) describe the
final algorithm and experimental-key migration.
