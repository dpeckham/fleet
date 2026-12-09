"""Read-only check for work a host wipe would destroy.

The scan runs on the host as a POSIX shell script. It reads git metadata and
does not fetch, commit, reset, stash, or delete. Python turns that record
stream into the operator report.
"""

from __future__ import annotations

import json
import re

from .inventory import FleetError, check_search_root, root_dir
from .runner import probe

SCAN_TIMEOUT = 180
INCUS_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
RECORD_TAGS = {
    "DONE", "WARN", "ROOT", "REPO", "REPO_END", "STAGED", "UNSTAGED", "UNTRACKED",
    "UNPUSHED", "COMMIT", "NO_REMOTE", "STASH", "WORK",
}

# (mode, path). work mode also reports non-git project directories.
# git mode only reports repositories. ~ is the SSH user's home.
DEFAULT_HOST_ROOTS = (
    ("work", "~/code"),
    ("work", "~/src"),
    ("work", "~/projects"),
    ("work", "~/work"),
    ("work", "~/dev"),
    ("work", "~/repos"),
    ("git", "~"),
    ("git", "/var/lib/fleet/factory"),
    ("git", "/var/lib/fleet"),
)
# Inside a running instance, ~ would be root's home. Use absolute paths.
DEFAULT_GUEST_ROOTS = (
    ("work", "/home"),
    ("git", "/var/lib/fleet/factory"),
    ("git", "/var/lib/fleet"),
)


def script_path():
    path = root_dir() / "scripts" / "deprovision_scan.sh"
    if not path.is_file():
        raise FleetError("deprovision scan script is missing")
    return path


def host_scan_roots(host, extra):
    chosen = []
    seen = set()
    for mode, path in (
        *DEFAULT_HOST_ROOTS,
        *(("work", item) for item in host.search_roots),
        *(("work", item) for item in extra),
    ):
        check_search_root(path)
        key = (mode, path)
        if key not in seen:
            seen.add(key)
            chosen.append(key)
    return tuple(chosen)


def parse_records(blob):
    if isinstance(blob, str):
        blob = blob.encode()
    if not isinstance(blob, (bytes, bytearray)):
        raise FleetError("scan output has an invalid record")
    records = []
    index = 0
    size = len(blob)

    def read_line(pos):
        end = blob.find(b"\n", pos)
        if end < 0:
            raise FleetError("scan output was truncated")
        return blob[pos:end], end + 1

    while index < size:
        tag_bytes, index = read_line(index)
        if not re.fullmatch(rb"[A-Z][A-Z_]*", tag_bytes):
            raise FleetError("scan output has an invalid record")
        count_bytes, index = read_line(index)
        if not count_bytes.isdigit() or int(count_bytes) > 8:
            raise FleetError("scan output has an invalid record")
        fields = []
        for _ in range(int(count_bytes)):
            length_bytes, index = read_line(index)
            if not length_bytes.isdigit() or int(length_bytes) > 1_000_000:
                raise FleetError("scan output has an invalid record")
            length = int(length_bytes)
            if index + length > size:
                raise FleetError("scan output was truncated")
            fields.append(blob[index:index + length].decode("utf-8", "surrogateescape"))
            index += length
        tag = tag_bytes.decode()
        if tag not in RECORD_TAGS:
            raise FleetError("scan output has an invalid record")
        records.append((tag, fields))
        if len(records) > 1_000_000:
            raise FleetError("scan output has an invalid record")
    return records


def _blank_repo(path, location, instance):
    return {
        "path": path,
        "location": location,
        "instance": instance,
        "staged": [],
        "unstaged": [],
        "untracked": [],
        "unpushed": [],
        "branches_without_remote": [],
        "stashes": [],
        "warnings": [],
        "needs_attention": False,
    }


def _needs_attention(repo):
    return bool(
        repo["staged"] or repo["unstaged"] or repo["untracked"] or repo["unpushed"]
        or repo["branches_without_remote"] or repo["stashes"] or repo["warnings"]
    )


def interpret(records, *, location, instance):
    roots = []
    repos = []
    works = []
    warnings = []
    current = None
    group = None
    saw_done = False
    for tag, fields in records:
        if saw_done:
            raise FleetError("scan output continued after DONE")
        if tag == "DONE":
            if fields:
                raise FleetError("scan output has an invalid record")
            saw_done = True
            continue
        if tag == "WARN":
            if len(fields) != 1 or not fields[0]:
                raise FleetError("scan output has an invalid record")
            if current is None:
                warnings.append(fields[0])
            else:
                current["warnings"].append(fields[0])
            continue
        if tag == "ROOT":
            if len(fields) != 3:
                raise FleetError("scan output has an invalid record")
            state, mode, path = fields
            if state not in {"scanned", "absent", "unreadable"} or mode not in {"work", "git"} or not path:
                raise FleetError("scan output has an invalid record")
            roots.append({
                "path": path, "mode": mode, "state": state,
                "location": location, "instance": instance,
            })
            continue
        if tag == "WORK":
            if len(fields) != 2 or not fields[0] or not fields[1]:
                raise FleetError("scan output has an invalid record")
            works.append({
                "path": fields[0],
                "markers": [item for item in fields[1].split(",") if item],
                "location": location,
                "instance": instance,
            })
            continue
        if tag == "REPO":
            if current is not None or len(fields) != 1 or not fields[0]:
                raise FleetError("scan output has an invalid record")
            current = _blank_repo(fields[0], location, instance)
            group = None
            continue
        if tag == "REPO_END":
            if current is None or fields:
                raise FleetError("scan output has an invalid record")
            current["needs_attention"] = _needs_attention(current)
            repos.append(current)
            current = None
            group = None
            continue
        if current is None:
            raise FleetError("scan output has an invalid record")
        if tag in {"STAGED", "UNSTAGED", "UNTRACKED", "NO_REMOTE", "STASH"}:
            if len(fields) != 1 or not fields[0]:
                raise FleetError("scan output has an invalid record")
            key = {
                "STAGED": "staged", "UNSTAGED": "unstaged", "UNTRACKED": "untracked",
                "NO_REMOTE": "branches_without_remote", "STASH": "stashes",
            }[tag]
            current[key].append(fields[0])
            continue
        if tag == "UNPUSHED":
            if len(fields) != 3 or not fields[0] or not fields[1].isdigit() or fields[2] not in {"yes", "no"}:
                raise FleetError("scan output has an invalid record")
            count = int(fields[1])
            if count < 1:
                raise FleetError("scan output has an invalid record")
            group = {
                "branch": fields[0],
                "count": count,
                "has_upstream": fields[2] == "yes",
                "commits": [],
            }
            current["unpushed"].append(group)
            continue
        if tag == "COMMIT":
            if group is None or len(fields) != 2 or not fields[0]:
                raise FleetError("scan output has an invalid record")
            if len(group["commits"]) >= group["count"]:
                raise FleetError("scan output has an invalid record")
            group["commits"].append({"sha": fields[0], "subject": fields[1]})
            continue
        raise FleetError("scan output has an invalid record")
    if not saw_done or current is not None:
        raise FleetError("scan output was truncated")
    return roots, repos, works, warnings


def finish_scan(roots, warnings, *, instance=None):
    suffix = f"on Incus instance {instance}" if instance else "on the host"
    found = list(warnings)
    if not any(root["state"] == "scanned" for root in roots):
        found.append(f"no search path exists {suffix}")
    for root in roots:
        if root["state"] == "unreadable":
            found.append(f"cannot read {root['path']} {suffix}")
    return found


def dedupe_work(works):
    chosen = []
    seen = set()
    for work in works:
        key = (work.get("instance"), work["path"])
        if key not in seen:
            seen.add(key)
            chosen.append(work)
    return chosen


def run_scan(host, roots, depth, *, prefix=(), location="host", instance=None):
    if not roots:
        raise FleetError("no search roots")
    args = ["sh", "-s", "--", "--depth", str(depth), "--"]
    for mode, path in roots:
        if mode not in {"work", "git"}:
            raise FleetError("invalid search mode")
        check_search_root(path)
        args.extend([mode, path])
    blob = probe(
        host, [*prefix, *args], stdin=script_path().read_text(),
        timeout=SCAN_TIMEOUT, binary=True,
    )
    roots_found, repos, works, warnings = interpret(
        parse_records(blob), location=location, instance=instance,
    )
    return roots_found, repos, works, finish_scan(roots_found, warnings, instance=instance)


def incus_installed(host):
    try:
        probe(host, ["sh", "-c", "command -v incus >/dev/null"], timeout=30)
    except FleetError as error:
        if str(error) == f"cannot query {host.name} (exit 1)":
            return False
        raise
    return True


def incus_prefix(host, name):
    if not INCUS_NAME.fullmatch(name):
        raise FleetError(f"unexpected Incus instance name {name!r}")
    return [
        "sudo", "-n", "incus", "--project", host.project, "exec", name,
        "--force-noninteractive", "--",
    ]


def scan_incus(host, depth):
    if not incus_installed(host):
        return {"installed": False, "instances": [], "roots": [], "repos": [], "works": [], "warnings": []}
    try:
        listed = json.loads(probe(
            host,
            ["sudo", "-n", "incus", "--project", host.project, "list", "--format", "json"],
            timeout=60,
        ))
    except (FleetError, json.JSONDecodeError, TypeError) as error:
        return {
            "installed": True, "instances": [], "roots": [], "repos": [], "works": [],
            "warnings": [f"cannot list Incus instances: {error}"],
        }
    if not isinstance(listed, list):
        return {
            "installed": True, "instances": [], "roots": [], "repos": [], "works": [],
            "warnings": ["cannot list Incus instances: unexpected response"],
        }
    warnings = []
    instances = []
    roots = []
    repos = []
    works = []
    for entry in listed:
        if not isinstance(entry, dict):
            warnings.append("skipping an Incus instance with an unexpected record")
            continue
        name = entry.get("name", "")
        status = str(entry.get("status", "unknown"))
        if not isinstance(name, str) or not INCUS_NAME.fullmatch(name):
            warnings.append("skipping an Incus instance with an unexpected name")
            continue
        if status.lower() != "running":
            instances.append({"name": name, "status": status, "scanned": False})
            warnings.append(
                f"Incus instance {name} is {status} and was not entered. "
                "Start it and run fleet deprovision again, or pass --no-incus after inspecting it."
            )
            continue
        try:
            scanned_roots, scanned_repos, scanned_works, scanned_warnings = run_scan(
                host, DEFAULT_GUEST_ROOTS, depth, prefix=incus_prefix(host, name),
                location="incus", instance=name,
            )
        except FleetError as error:
            instances.append({"name": name, "status": status, "scanned": False})
            warnings.append(f"cannot scan Incus instance {name}: {error}")
            continue
        instances.append({"name": name, "status": status, "scanned": True})
        roots.extend(scanned_roots)
        repos.extend(scanned_repos)
        works.extend(scanned_works)
        warnings.extend(scanned_warnings)
    return {
        "installed": True, "instances": instances, "roots": roots,
        "repos": repos, "works": works, "warnings": warnings,
    }


def inspect_host(host, extra_roots=(), *, incus_mode="auto", depth=5):
    if incus_mode not in {"auto", "on", "off"}:
        raise FleetError("invalid incus mode")
    if not isinstance(depth, int) or not 1 <= depth <= 20:
        raise FleetError("depth must be from 1 to 20")
    roots, repos, works, warnings = run_scan(host, host_scan_roots(host, extra_roots), depth)
    incus = {"mode": incus_mode, "project": host.project, "installed": None, "instances": []}
    if incus_mode != "off":
        found = scan_incus(host, depth)
        incus["installed"] = found["installed"]
        incus["instances"] = found["instances"]
        roots = [*roots, *found["roots"]]
        repos = [*repos, *found["repos"]]
        works = [*works, *found["works"]]
        warnings = [*warnings, *found["warnings"]]
        if incus_mode == "on" and not found["installed"]:
            warnings.append("incus is not installed on this host")
    report = {
        "command": "deprovision",
        "host": host.name,
        "address": host.address,
        "user": host.user,
        "read_only": True,
        "fetched": False,
        "roots": roots,
        "incus": incus,
        "repositories": repos,
        "work_directories": dedupe_work(works),
        "warnings": warnings,
    }
    report["clean"] = not warnings and not report["work_directories"] and not any(
        repo["needs_attention"] for repo in repos
    )
    return report


def _where(path, instance):
    if instance:
        return f"{path} (incus {instance})"
    return path


def _section(lines, title, items, limit=30):
    if not items:
        return
    lines.append(f"  {title}: {len(items)}")
    for item in items[:limit]:
        lines.append(f"    {item}")
    extra = len(items) - limit
    if extra > 0:
        lines.append(f"    and {extra} more")


def _render_repo(repo):
    lines = [_where(repo["path"], repo.get("instance"))]
    _section(lines, "staged changes", repo["staged"])
    _section(lines, "unstaged changes", repo["unstaged"])
    _section(lines, "untracked files", repo["untracked"])
    for group in repo["unpushed"]:
        upstream = "no upstream configured" if not group["has_upstream"] else "upstream is set"
        lines.append(f"  commits not on any remote: {group['branch']} ({group['count']}; {upstream})")
        for commit in group["commits"]:
            lines.append(f"    {commit['sha']} {commit['subject']}")
        hidden = group["count"] - len(group["commits"])
        if hidden > 0:
            lines.append(f"    and {hidden} more")
    _section(lines, "local branches without a remote", repo["branches_without_remote"])
    _section(lines, "stashes", repo["stashes"])
    for warning in repo["warnings"]:
        lines.append(f"  {warning}")
    return lines


def render_report(report):
    who = f"{report['user']}@{report['address']}" if report["user"] else report["address"]
    lines = [
        f"Read-only check of {report['host']} ({who}).",
        "This check only reads. It does not fetch or change the host.",
        "",
        "Searched:",
    ]
    for root in report["roots"]:
        lines.append(f"  {_where(root['path'], root.get('instance'))}  {root['mode']}, {root['state']}")
    incus = report["incus"]
    if incus["mode"] == "off":
        lines.append("Incus instances were not scanned (--no-incus).")
    elif incus.get("installed") is False:
        lines.append("Incus is not installed on this host; instances were not scanned.")
    elif not incus["instances"]:
        lines.append(f"Incus project {incus['project']} has no instances.")
    else:
        for instance in incus["instances"]:
            if instance["scanned"]:
                lines.append(f"Scanned running Incus instance {instance['name']}.")
            else:
                lines.append(
                    f"Incus instance {instance['name']} is {instance['status']} and was not entered."
                )
    lines.append("")
    dirty = [repo for repo in report["repositories"] if repo["needs_attention"]]
    clean_repos = [repo for repo in report["repositories"] if not repo["needs_attention"]]
    if dirty or report["work_directories"] or report["warnings"]:
        lines.append("Needs attention:")
        lines.append("")
        for repo in dirty:
            lines.extend(_render_repo(repo))
            lines.append("")
        for work in report["work_directories"]:
            markers = ", ".join(work["markers"])
            lines.append(_where(work["path"], work.get("instance")))
            lines.append(f"  not a git repository ({markers})")
            lines.append("")
        for warning in report["warnings"]:
            lines.append(f"Warning: {warning}")
        if clean_repos:
            lines.append("")
            lines.append("No findings in:")
            for repo in clean_repos:
                lines.append(f"  {_where(repo['path'], repo.get('instance'))}")
        lines.append("")
        lines.append("Stop. Work on this host still needs attention.")
    else:
        if clean_repos:
            lines.append("Repositories:")
            for repo in clean_repos:
                lines.append(f"  {_where(repo['path'], repo.get('instance'))}")
            lines.append("")
        lines.append("Nothing needs attention.")
        lines.append("Clean to proceed.")
    return "\n".join(lines) + "\n"
