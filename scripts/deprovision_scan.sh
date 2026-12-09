#!/bin/sh
# Read-only inventory of git working trees and project directories.
# Prints a length-prefixed record stream for `fleet deprovision`.
# Never fetches, writes configuration, or changes a work tree.
# Allowed git commands: diff-index, diff-files, ls-files, for-each-ref,
# rev-list, log, stash list, submodule foreach, symbolic-ref, rev-parse.
set -eu
LC_ALL=C
export LC_ALL
export GIT_TERMINAL_PROMPT=0
export GIT_OPTIONAL_LOCKS=0

# Project manifests. A non-git directory that has one of these at its top is
# reported. Notes, data, and caches are not. Directory symlinks are not followed;
# a symlink used as a search root is resolved.
MARKERS="package.json pyproject.toml Cargo.toml go.mod flake.nix default.nix Makefile makefile GNUmakefile composer.json Gemfile CMakeLists.txt mix.exs build.gradle build.gradle.kts pom.xml deno.json deno.jsonc requirements.txt setup.py setup.cfg Pipfile Package.swift stack.yaml pubspec.yaml Justfile justfile shard.yml build.sbt"

die() {
  printf '%s\n' "$1" >&2
  exit 1
}

command -v git >/dev/null 2>&1 || die "git is not installed"
command -v grep >/dev/null 2>&1 || die "grep is not installed"

# Records go to the original stdout. Command substitutions capture git output
# on fd 1 and must not swallow a warning record.
exec 3>&1

emit() {
  tag=$1
  shift
  {
    printf '%s\n%d\n' "$tag" "$#"
    for field in "$@"; do
      printf '%d\n%s' "${#field}" "$field"
    done
  } >&3
}

TAB=$(printf '\t')
REPO=
SEEN=
WORK_MARKERS=

git_ro() {
  # safe.directory=* is per invocation. incus exec is root, and a repository
  # owned by the guest user would otherwise be refused. Nothing is written.
  git --no-pager --no-optional-locks \
    -c 'safe.directory=*' \
    -c core.quotepath=false \
    -c core.fsmonitor= \
    -C "$REPO" "$@"
}

expand_path() {
  # Do not write a bare tilde in a parameter pattern: the shell expands it.
  case $1 in
    \~|\~/*)
      if [ -z "${HOME:-}" ]; then
        die "HOME is not set"
      fi
      ;;
  esac
  case $1 in
    \~)
      printf '%s\n' "$HOME"
      ;;
    \~/*)
      rest=${1#?}
      rest=${rest#/}
      printf '%s\n' "$HOME/$rest"
      ;;
    *)
      printf '%s\n' "$1"
      ;;
  esac
}

seen_repo() {
  printf '%s\n' "$SEEN" | grep -F -x -q -- "$1"
}

mark_repo() {
  SEEN="$SEEN
$1"
}

skip_name() {
  case $1 in
    .*) return 0 ;;
    node_modules|vendor|Library|Applications|Downloads|Movies|Music|Pictures|Public|Desktop)
      return 0 ;;
    snap|site-packages|dist-packages|bower_components|Pods|DerivedData|lost+found)
      return 0 ;;
    __pycache__) return 0 ;;
  esac
  return 1
}

is_git() {
  [ -d "$1/.git" ] || [ -f "$1/.git" ]
}

work_markers() {
  WORK_MARKERS=
  for name in $MARKERS; do
    if [ -f "$1/$name" ] && [ ! -L "$1/$name" ]; then
      if [ -n "$WORK_MARKERS" ]; then
        WORK_MARKERS="$WORK_MARKERS,$name"
      else
        WORK_MARKERS=$name
      fi
    fi
  done
  [ -n "$WORK_MARKERS" ]
}

has_git_child() {
  for child in "$1"/*; do
    if [ -d "$child" ] && [ ! -L "$child" ] && is_git "$child"; then
      return 0
    fi
  done
  return 1
}

safe_subpath() {
  rest=$1
  while [ -n "$rest" ]; do
    segment=${rest%%/*}
    case $rest in
      */*) rest=${rest#*/} ;;
      *) rest= ;;
    esac
    case $segment in
      ""|.|..) return 1 ;;
    esac
  done
  [ -n "$1" ]
}

short_detail() {
  printf '%.400s' "$1"
}

emit_name_status() {
  kind_tag=$1
  data=$2
  if [ -z "$data" ]; then
    return
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    kind=${line%%"$TAB"*}
    path=${line#*"$TAB"}
    emit "$kind_tag" "$kind $path"
  done <<EOF
$data
EOF
}

emit_lines() {
  kind_tag=$1
  data=$2
  if [ -z "$data" ]; then
    return
  fi
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    emit "$kind_tag" "$line"
  done <<EOF
$data
EOF
}

collect_name_status() {
  # $1 is diff-index or diff-files; remaining args are passed through.
  label=$1
  shift
  if ! data=$(git_ro "$@" 2>/dev/null); then
    detail=$(git_ro "$@" 2>&1 >/dev/null || true)
    emit WARN "cannot read $label in $REPO: $(short_detail "$detail")"
    data=
  fi
  printf '%s' "$data"
}

audit_repo() {
  canon=$(cd -P -- "$1" && pwd) || {
    emit WARN "cannot read $1"
    return
  }
  if seen_repo "$canon"; then
    return
  fi
  mark_repo "$canon"
  REPO=$canon
  emit REPO "$REPO"

  if git_ro rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
    base=HEAD
  else
    # Constant empty-tree id. Used only when the repository has no commit yet,
    # so staged files on an unborn branch are still visible.
    base=4b825dc642cb6eb9a060e54bf8d69288fbee4904
  fi
  staged=$(collect_name_status "staged changes" diff-index --cached --name-status --no-renames "$base")
  emit_name_status STAGED "$staged"
  unstaged=$(collect_name_status "unstaged changes" diff-files --name-status --no-renames)
  emit_name_status UNSTAGED "$unstaged"
  if ! untracked=$(git_ro ls-files --others --exclude-standard 2>/dev/null); then
    detail=$(git_ro ls-files --others --exclude-standard 2>&1 >/dev/null || true)
    emit WARN "cannot list untracked files in $REPO: $(short_detail "$detail")"
    untracked=
  fi
  emit_lines UNTRACKED "$untracked"

  # for-each-ref treats %09 as a tab. Pretty formats use %x09 instead.
  if ! branches=$(git_ro for-each-ref --format='%(refname:short)%09%(upstream:short)' refs/heads 2>/dev/null); then
    emit WARN "cannot list branches in $REPO"
    branches=
  fi
  if ! remotes=$(git_ro for-each-ref --format='%(refname:short)' refs/remotes 2>/dev/null); then
    emit WARN "cannot list remote-tracking branches in $REPO"
    remotes=
  fi
  remote_branches=
  if [ -n "$remotes" ]; then
    while IFS= read -r ref; do
      [ -n "$ref" ] || continue
      case $ref in
        */HEAD) continue ;;
      esac
      remote_branches="$remote_branches
${ref#*/}"
    done <<EOF
$remotes
EOF
  fi

  if [ -n "$branches" ]; then
    while IFS= read -r line; do
      [ -n "$line" ] || continue
      case $line in
        *"$TAB"*)
          branch=${line%%"$TAB"*}
          upstream=${line#*"$TAB"}
          ;;
        *)
          branch=$line
          upstream=
          ;;
      esac
      if [ -n "$upstream" ]; then
        has_upstream=yes
      else
        has_upstream=no
      fi
      if ! printf '%s\n' "$remote_branches" | grep -F -x -q -- "$branch"; then
        emit NO_REMOTE "$branch"
      fi
      if ! count=$(git_ro rev-list --count "$branch" --not --remotes 2>/dev/null); then
        emit WARN "cannot count commits on $branch in $REPO"
        continue
      fi
      case $count in
        ''|*[!0-9]*) emit WARN "bad commit count on $branch in $REPO"; continue ;;
      esac
      if [ "$count" -gt 0 ]; then
        emit UNPUSHED "$branch" "$count" "$has_upstream"
        if commits=$(git_ro log --max-count=20 --format='%h%x09%s' "$branch" --not --remotes 2>/dev/null); then
          if [ -n "$commits" ]; then
            while IFS= read -r clog; do
              [ -n "$clog" ] || continue
              sha=${clog%%"$TAB"*}
              subject=${clog#*"$TAB"}
              emit COMMIT "$sha" "$subject"
            done <<EOF
$commits
EOF
          fi
        else
          emit WARN "cannot list commit subjects on $branch in $REPO"
        fi
      fi
    done <<EOF
$branches
EOF
  fi

  if ! git_ro symbolic-ref --quiet HEAD >/dev/null 2>&1; then
    if git_ro rev-parse --verify --quiet HEAD >/dev/null 2>&1; then
      if count=$(git_ro rev-list --count HEAD --not --branches --remotes 2>/dev/null); then
        case $count in
          ''|*[!0-9]*) emit WARN "bad detached commit count in $REPO" ;;
          0) ;;
          *)
            emit UNPUSHED HEAD "$count" no
            if commits=$(git_ro log --max-count=20 --format='%h%x09%s' HEAD --not --branches --remotes 2>/dev/null); then
              if [ -n "$commits" ]; then
                while IFS= read -r clog; do
                  [ -n "$clog" ] || continue
                  sha=${clog%%"$TAB"*}
                  subject=${clog#*"$TAB"}
                  emit COMMIT "$sha" "$subject"
                done <<EOF
$commits
EOF
              fi
            else
              emit WARN "cannot list detached commits in $REPO"
            fi
            ;;
        esac
      else
        emit WARN "cannot inspect detached HEAD in $REPO"
      fi
    fi
  fi

  if ! stashes=$(git_ro stash list 2>/dev/null); then
    emit WARN "cannot list stashes in $REPO"
  else
    emit_lines STASH "$stashes"
  fi

  subs=
  if [ -f "$REPO/.gitmodules" ]; then
    # shellcheck disable=SC2016
    if ! subs=$(git_ro submodule foreach --recursive --quiet 'printf "%s\n" "$displaypath"' 2>/dev/null); then
      emit WARN "cannot list submodules in $REPO"
      subs=
    fi
  fi
  emit REPO_END
  parent=$REPO
  if [ -n "$subs" ]; then
    while IFS= read -r display; do
      [ -n "$display" ] || continue
      if ! safe_subpath "$display"; then
        emit WARN "skipping unusual submodule path in $parent"
        continue
      fi
      if is_git "$parent/$display"; then
        audit_repo "$parent/$display"
      fi
    done <<EOF
$subs
EOF
  fi
}

scan_dir() {
  dir=$1
  depth=$2
  mode=$3
  if [ ! -d "$dir" ] || [ -L "$dir" ] || [ ! -r "$dir" ] || [ ! -x "$dir" ]; then
    emit WARN "cannot read $dir"
    return
  fi
  if is_git "$dir"; then
    audit_repo "$dir"
    return
  fi
  if [ "$mode" = work ] && work_markers "$dir"; then
    if has_git_child "$dir"; then
      :
    else
      emit WORK "$dir" "$WORK_MARKERS"
      return
    fi
  fi
  if [ "$depth" -le 0 ]; then
    return
  fi
  parent=${dir##*/}
  for child in "$dir"/*; do
    [ -e "$child" ] || continue
    if [ -L "$child" ] || [ ! -d "$child" ]; then
      continue
    fi
    base=${child##*/}
    if skip_name "$base"; then
      continue
    fi
    if [ "$parent" = go ] && [ "$base" = pkg ]; then
      continue
    fi
    scan_dir "$child" "$((depth - 1))" "$mode"
  done
}

scan_root() {
  mode=$1
  path=$2
  case $mode in
    work|git) ;;
    *) die "invalid search mode" ;;
  esac
  expanded=$(expand_path "$path")
  if [ ! -e "$expanded" ]; then
    emit ROOT absent "$mode" "$expanded"
    return
  fi
  if [ -L "$expanded" ]; then
    if [ ! -d "$expanded" ]; then
      emit ROOT unreadable "$mode" "$expanded"
      return
    fi
  elif [ ! -d "$expanded" ]; then
    emit ROOT unreadable "$mode" "$expanded"
    return
  fi
  canon=$(cd -P -- "$expanded" && pwd) || {
    emit ROOT unreadable "$mode" "$expanded"
    return
  }
  case $canon in
    /|/proc|/proc/*|/sys|/sys/*|/dev|/dev/*|/run|/run/*)
      emit WARN "refusing to scan $canon"
      emit ROOT unreadable "$mode" "$expanded"
      return
      ;;
  esac
  emit ROOT scanned "$mode" "$canon"
  scan_dir "$canon" "$DEPTH" "$mode"
}

DEPTH=5
while [ "$#" -gt 0 ]; do
  case $1 in
    --depth)
      [ "$#" -ge 2 ] || die "missing depth"
      DEPTH=$2
      shift 2
      ;;
    --)
      shift
      break
      ;;
    *)
      die "unknown argument"
      ;;
  esac
done
case $DEPTH in
  1|2|3|4|5|6|7|8|9|10|11|12|13|14|15|16|17|18|19|20) ;;
  *) die "invalid depth" ;;
esac
if [ "$#" -eq 0 ]; then
  die "no search roots"
fi
while [ "$#" -gt 0 ]; do
  [ "$#" -ge 2 ] || die "search root missing a path"
  scan_root "$1" "$2"
  shift 2
done
emit DONE
