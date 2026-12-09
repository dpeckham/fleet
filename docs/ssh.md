# Host SSH policy

The NixOS host enforces:

- SSH enabled, accessible only on configured management interfaces.
- A normal administrator account; root SSH login denied.
- Public-key-only authentication; no passwords or keyboard-interactive fallback.
- The signature algorithms in `services/ssh/policy.json`, for user authentication
  and host identity alike. For now those are final `ssh-mldsa44-ed25519` and
  `ssh-ed25519`. ML-DSA is listed first, so a host or client that implements it
  still prefers it.
- The key exchanges in that file, most preferred first. They are the hybrid
  post-quantum algorithms (`mlkem768x25519-sha256`, then the `sntrup761x25519`
  hybrids). Fleet enables the ones the local OpenSSH implements.
- Declared administrator keys, not arbitrary additions to home `authorized_keys`.

`ed25519-sk`, RSA and ECDSA keys are not accepted. The policy's key exchanges
are the hybrid algorithms above, so RSA and DSA key exchange are not offered.
Ciphers and MACs stay on the OpenSSH defaults, which on these releases exclude
the weak algorithms. OpenSSH 10.4/10.5's experimental
`ssh-mldsa44-ed25519@openssh.com` format is incompatible with the final format and
must be regenerated, not renamed.

## Why Ed25519 is accepted for now

This is deliberate, and temporary by intent. Ubuntu 26.04 LTS ships OpenSSH
10.2p1. The OpenSSH that Apple ships with macOS is 9.9. Neither has final
`ssh-mldsa44-ed25519`, which needs OpenSSH 10.6p2 or newer. Requiring only that
algorithm would leave those hosts and clients unable to authenticate.

`ssh-ed25519` is a normal fleet signature on every host. `ssh-mldsa44-ed25519`
stays accepted. Hosts and clients that implement it keep using it, because it
is first in the policy.

Key exchange prefers the hybrid algorithms. Ubuntu 10.2 and Apple's OpenSSH 9.9
both implement them, so fleet offers the ones each binary advertises, in policy
order. A signature has to resist forgery only at the moment of login. The hybrid
key exchange is what protects a session recorded today.

When every managed host and every client has OpenSSH 10.6p2 or newer, require
ML-DSA again: remove the `ssh-ed25519` entry from `signatures` in
`services/ssh/policy.json`, remove Ed25519 administrator keys from private host
settings, and rebuild. Until that edit, Ed25519 is part of the fleet policy.

## Create your administrator key on your own computer

Either type is accepted. An Ed25519 key works with Ubuntu 26.04, the macOS
client, and the mise-managed client:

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
policy to the algorithms that client implements and forces them. A current client
prefers ML-DSA signatures and also offers Ed25519. The macOS client uses Ed25519.
Key exchange is the hybrid algorithms that client implements, in policy order. A
client with none of the policy's signature or key-exchange algorithms is refused.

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

The host has one host key per signature algorithm it implements. NixOS, whose
OpenSSH can do both, generates one of each. Ubuntu enables the subset `sshd -Q`
reports. Which key a client checks depends on the client. `fleet` negotiates
ML-DSA where the client implements it, and Ed25519 otherwise. Plain `ssh` with a
newer client prefers a key type it already knows for the host, and otherwise
Ed25519. Read every fingerprint on the host console and compare each before
trusting it:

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

Ubuntu 26.04 LTS ships OpenSSH 10.2p1. That binary implements `ssh-ed25519` and
the hybrid key exchanges, and it does not implement final `ssh-mldsa44-ed25519`.
The fleet policy is the same on this host as on every other: both signatures are
accepted for now, and provisioning enables the intersection of
`services/ssh/policy.json` with what `sshd -Q` advertises. On 10.2p1 the result
is `ssh-ed25519` signatures over the hybrid key exchanges that binary advertises.

Put an Ed25519 administrator key in the private settings so the first login
works. An `ssh-mldsa44-ed25519` public key in the same file is valid. Autoinstall
installs the keys this Ubuntu OpenSSH implements. The ML-DSA key stays in the
private settings and is written when a later provision sees the algorithm in
`sshd -Q`. `services/ubuntu/release.json` records the signature algorithms this
Ubuntu OpenSSH implements, which is how the installer knows which key can log in.

Until the first provision, the installed system is the distro sshd with password
authentication already disabled and the administrator's public key in the home
directory. Provisioning replaces that with a root-owned
`AuthorizedKeysFile`, `PermitRootLogin no`, and the algorithm intersection.
Homedir `authorized_keys` edits do not grant access after that. Re-provision to
change keys.

`UsePAM yes` stays on because Ubuntu account handling expects it. It does not
turn password authentication back on.

When Ubuntu ships OpenSSH 10.6p2 or newer, add `ssh-mldsa44-ed25519` to
`openssh.signatures` in `services/ubuntu/release.json` if the first login should
accept that key. The running daemon picks the algorithm up from `sshd -Q` on the
next provision either way. Removing `ssh-ed25519` from the fleet policy is a
later decision, made when every host and client can do without it.

## macOS hosts

macOS Remote Login is not configured by fleet. Local Lima management needs no
host SSH. Managing a remote Mac requires Remote Login with its Ed25519 host key
verified out of band, the administrator's Ed25519 public key authorized for that
account, and a hybrid key exchange from the policy.

[OpenSSH 10.6 release notes](https://www.openssh.com/txt/release-10.6) describe the
final algorithm and experimental-key migration.
