# Factory identity and secrets

The software factory runs on an Ubuntu host as the unprivileged `factory` user.
It does not use the operator's GitHub login, SSH keys, or personal 1Password
vault. This page covers the identity fleet gives it. The factory's own behavior
is in its repository.

## What exists

| Piece | Where it lives | Made by |
| --- | --- | --- |
| A 1Password vault for factory secrets | 1Password | `op`, once (below) |
| A read-only service account per host | 1Password; its token is in that vault | `op`, once per host (below) |
| Two GitHub Apps, coder and reviewer | GitHub; private keys in the vault | `fleet github-app create` |

The provisioner does not read the vault yet. Until it does, a rebuilt host has
to be handed its secrets by hand. Minting repository tokens from the App keys
is the factory's job and lives in its repository.

## The vault and a host's service account

One vault holds what factory hosts read. A service account can be given this
vault and nothing else: 1Password does not allow a service account into a
Personal, Private, or Employee vault. Its token is the single secret a host is
handed. Everything else the host reads from the vault with it.

```sh
op vault create Factory --description "Secrets the factory hosts read. Not personal."
op service-account create <host> --vault Factory:read_items --raw
```

The second command prints the token once. Store it in the vault as an API
Credential item named `<host>-service-account`, in the `credential` field.
Pipe it there, or paste it in the 1Password app. Do not put it on a command
line or in a file in this checkout.

A service account's vault access cannot be changed later. To change it, create
a new service account and delete the old one.

Items a host reads:

| Item | Fields | Used for |
| --- | --- | --- |
| `<host>-service-account` | `credential` | The token itself, for building install media |
| `docker` | `username`, `credential` | Signing Docker Sandboxes in (`sbx login`) |
| `github-app-coder` | `credential`, `app_id`, `client_id`, `slug`, `name` | Minting the coder's repository tokens |
| `github-app-reviewer` | the same | Minting the reviewer's repository tokens |

The 1Password app labels the API Credential `username` field "key name".

## GitHub Apps

The factory acts on GitHub as two Apps. The coder pushes branches and opens
pull requests. The reviewer reviews them and merges the ones that pass. GitHub
does not let a pull request's author approve it, so a branch rule that requires
one approval keeps the coder from merging its own work.

```sh
fleet github-app create coder --name <login>-factory-coder
fleet github-app create reviewer --name <login>-factory-reviewer
```

App names are unique across all of GitHub, so include something of your own.
Each command opens GitHub in a browser. GitHub requires a person to confirm
the registration there; nothing else is manual. Fleet then exchanges GitHub's
one-time code for the App's private key and stores the key in the vault as
`github-app-<role>`. The key is not printed. GitHub issues it once, so if
1Password refuses the item, fleet saves the key to
`private/github-apps/github-app-<role>.pem` (mode 0600) and says so.

Both Apps are private to your account, receive no webhooks, and are registered
with the same repository permissions:

| Permission | Access | Why |
| --- | --- | --- |
| Contents | write | Push branches. Merging also counts as writing contents. |
| Pull requests | write | Open, review, and comment on pull requests |
| Issues | write | Comment on and label issues and pull requests |
| Checks, commit statuses, Actions | read | See whether CI passed, and why it failed |
| Metadata | read | Required by GitHub |

Neither App has the Workflows permission, so neither can change files under
`.github/workflows`. Neither has Administration.

The permissions are the same because the reviewer merges. What separates the
two is identity, and the narrower permissions the factory requests on each
token it mints: a token handed to a reviewing agent does not need to write
contents.

### Install the Apps on repositories

Registration grants access to nothing. Install each App on the repositories
the factory should work on, from the link `fleet github-app create` prints:

```text
https://github.com/apps/<app-name>/installations/new
```

Choose "Only select repositories". An App's key can mint a token for any
repository the App is installed on, so "All repositories" would put every
repository you own within reach of a compromised factory host.

### Branch rule

For the two-App split to mean anything, the default branch needs a rule:
changes arrive by pull request, with one approval from someone other than the
last pusher, and a new push dismisses earlier approvals.

### Start over

Delete the App in GitHub (Settings → Developer settings → GitHub Apps → the
App → Advanced), delete its item in the vault, and run `fleet github-app
create` again. The command refuses to run while the item exists.

## Validation

`mise run test` covers the manifest, the loopback callback (state check, host
check, a failed exchange, the timeout), and that the key reaches 1Password on
standard input and never as an argument. It does not contact GitHub or
1Password. Registering a real App and reading its key back is done by the
operator.
