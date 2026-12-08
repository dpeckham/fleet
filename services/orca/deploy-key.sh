# Create this user's deploy key for one GitHub repository and print its public half.
# Run with bash, as the user whose agents will use the key. Safe to run again.
#
# GitHub ties a deploy key to a single repository and recognises the repository by
# the key that is offered. So each repository gets its own key and its own SSH host
# alias, and Git is told to use that alias for the repository's ordinary GitHub
# URLs: cloning and pushing need no special address.
set -euo pipefail

repository=${1:-}
repository=${repository%.git}
if [ "$#" -ne 1 ] ||
  ! [[ "$repository" =~ ^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$ ]] ||
  [[ "$repository" == */. || "$repository" == */.. ]]; then
  echo "Usage: deploy-key <owner>/<repository>" >&2
  exit 1
fi

# "/" cannot occur in an owner or a repository name, so this is unambiguous.
name=${repository/\//--}
alias=github-$name
ssh_dir=$HOME/.ssh
key=$ssh_dir/deploy/$name

umask 077
mkdir -p "$ssh_dir/deploy" "$ssh_dir/config.d"

# No passphrase: agents use the key unattended. Its reach is one repository.
if [ ! -f "$key" ]; then
  ssh-keygen -q -t ed25519 -N "" -C "fleet deploy key for $repository" -f "$key"
fi

# An Include applies to every host only when it precedes the first Host block.
config=$ssh_dir/config
include='Include config.d/*'
if [ ! -f "$config" ]; then
  printf '%s\n' "$include" > "$config"
elif ! grep -qxF "$include" "$config"; then
  { printf '%s\n' "$include"; cat "$config"; } > "$config.new"
  mv "$config.new" "$config"
fi

cat > "$ssh_dir/config.d/$name" <<EOF
Host $alias
    HostName github.com
    HostKeyAlias github.com
    User git
    IdentityFile $key
    IdentitiesOnly yes
EOF

rewrite="url.git@$alias:$repository.insteadOf"
git config --global --unset-all "$rewrite" 2>/dev/null || true
for url in "git@github.com:$repository" "ssh://git@github.com/$repository" "https://github.com/$repository"; do
  git config --global --add "$rewrite" "$url"
done

cat "$key.pub"
