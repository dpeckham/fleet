# Host SSH policy

The NixOS host enforces:

- SSH enabled, accessible only on configured management interfaces.
- A normal administrator account; root SSH login denied.
- Public-key-only authentication; no passwords or keyboard-interactive fallback.
- Only the hybrid post-quantum key exchanges in `services/ssh/policy.json`. There
  is no classical key-exchange fallback.
- Only the signature algorithms in that file, for user authentication and host
  identity alike: final `ssh-mldsa44-ed25519`, and `ssh-ed25519` as an interim.
- Declared administrator keys, not arbitrary additions to home `authorized_keys`.

`ed25519-sk`, RSA and ECDSA keys are not accepted. OpenSSH 10.4/10.5's experimental
`ssh-mldsa44-ed25519@openssh.com` format is incompatible with the final format and
must be regenerated, not renamed.

## Why Ed25519 signatures are accepted for now

The OpenSSH that Apple ships with macOS has the hybrid key exchanges but not final
ML-DSA signatures. A host that accepts only ML-DSA cannot be reached with the stock
macOS client, and a Mac running Remote Login cannot present an ML-DSA host key.

The two halves of the policy protect different things. Key exchange protects the
confidentiality of a session that is recorded today and attacked later, so it stays
post-quantum only. A signature has to resist forgery only at the moment of login,
so Ed25519 remains sound until a quantum computer can forge one in real time.

This is an interim. When every client and every managed Mac has OpenSSH 10.6p2 or
newer, remove the `ssh-ed25519` entry from `signatures` in `services/ssh/policy.json`,
remove Ed25519 keys from the host's private administrator keys, and rebuild.

## Create your administrator key on your own computer

Either type is accepted. An Ed25519 key works with every client, including the one
macOS ships:

```sh
ssh-keygen -t ed25519 -f ~/.ssh/fleet_admin_ed25519
```

A final hybrid key needs OpenSSH 10.6p2 or newer on every client that will use it.
From the fleet checkout:

```sh
mise install
mise exec -- ssh -V
mise exec -- ssh-keygen -t mldsa44-ed25519 -f ~/.ssh/fleet_admin
```

Use a passphrase and a fresh filename. Never overwrite an existing key during a
migration. A hybrid `.pub` file must start with `ssh-mldsa44-ed25519` without the
vendor suffix. Only the public file is supplied/pasted into the host bootstrap.
Private keys stay on your computer and are never copied to the host or Git.

The bootstrap validates the public-key type and encoding before activating the
new SSH configuration. On reruns, existing private settings must also satisfy
the policy; enrollment outside it fails before activation.

To enroll another key on an adopted host, add its public key to `fleet.adminKeys`
in the host's private `host-settings.json`, then rerun the bootstrap. Keep the
existing key enrolled and a session open until a login with the new key succeeds.
Update those private settings deliberately; there is no automatic downgrade or
deletion of existing key files.

## Client and host compatibility

`fleet` runs the first `ssh` on `PATH`, which inside this checkout is the project's
mise-managed client. `FLEET_SSH` may select another executable. Fleet narrows the
policy to the algorithms that client implements and forces them: a current client
prefers ML-DSA signatures, the macOS client uses Ed25519, and a client without a
hybrid key exchange is refused. No classical key exchange is ever offered.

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

Plain `ssh` does not get these options from fleet. Give the host its own entry in
your SSH configuration: its `IdentityFile`, `IdentitiesOnly yes`, the policy's
`KexAlgorithms`, and `StrictHostKeyChecking yes`. Do not name `ssh-mldsa44-ed25519`
in a configuration file that an older client also reads. A client that does not know
the algorithm rejects the whole file, for every host.

## Host identity

The host has one host key per signature algorithm in the policy, generated on the
host at runtime. Which one a client checks depends on the client. `fleet`
negotiates ML-DSA where the client implements it. The macOS client can only use
Ed25519. Plain `ssh` with a newer client prefers a key type it already knows for
the host, and otherwise Ed25519. Read every fingerprint on the host console and
compare each before trusting it:

```sh
for key in /etc/ssh/ssh_host_*_key.pub; do ssh-keygen -l -f "$key"; done
```

An `ssh_host_ed25519_key` left by the original installation is reused, not
regenerated.

The CLI requires an already verified `known_hosts` entry for the algorithm it
negotiates. Do not disable host-key checking or blindly trust `ssh-keyscan` output.
A new or changed host key is an identity change and must be verified just like
first contact.

Fleet never copies your client private key to the server. Guest administration
uses `incus exec` instead of SSH.

## Ubuntu hosts

Ubuntu 26.04 LTS ships OpenSSH 10.2p1. The policy's `hostMinimumVersion` is
10.6p2, the first OpenSSH with final `ssh-mldsa44-ed25519` signatures, so an
Ubuntu host cannot present an ML-DSA host key or accept an ML-DSA user key
until its `sshd` grows that algorithm.

The provisioner asks `sshd -Q` and enables the intersection with
`services/ssh/policy.json`. It does not add a classical key exchange. On 10.2p1
the expected result is `ssh-ed25519` signatures over the hybrid key exchanges
that binary advertises. `services/ubuntu/release.json` lists the signature
algorithms autoinstall will accept; today that list is only `ssh-ed25519`.
Put an Ed25519 administrator key in the private settings. A client that offers
only ML-DSA cannot log in. Fleet's client also offers Ed25519, and so does the
macOS client, over the hybrid key exchanges they share with this server.

Until the first provision, the installed system is the distro sshd with password
authentication already disabled and the administrator's public key in the home
directory. Provisioning replaces that with a root-owned
`AuthorizedKeysFile`, `PermitRootLogin no`, and the algorithm intersection.
Homedir `authorized_keys` edits do not grant access after that. Re-provision to
change keys.

`UsePAM yes` stays on because Ubuntu account handling expects it. It does not
turn password authentication back on.

When Ubuntu ships OpenSSH 10.6p2 or newer, the next provision notices the new
algorithm in `sshd -Q` and starts using it. Update `openssh.signatures` in
`services/ubuntu/release.json` so autoinstall accepts the same keys, and record
that the gap has closed.

## macOS hosts

macOS Remote Login is not configured by fleet. Local Lima management needs no
host SSH. Managing a remote Mac requires Remote Login with its Ed25519 host key
verified out of band, the administrator's Ed25519 public key authorized for that
account, and a hybrid key exchange from the policy. A server without one is a
visible compatibility failure, not an exception that silently weakens this policy.

[OpenSSH 10.6 release notes](https://www.openssh.com/txt/release-10.6) describe the
final algorithm and experimental-key migration.
