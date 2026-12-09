"""Read-only deprovision scan. Fixture repos stand in for a host; nothing here is wiped."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from fleet import deprovision, runner
from fleet.cli import cli
from fleet.inventory import FleetError, Host, Inventory

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "deprovision_scan.sh"


def encode(tag, *fields):
    blob = f"{tag}\n{len(fields)}\n".encode()
    for field in fields:
        data = field.encode()
        blob += f"{len(data)}\n".encode() + data
    return blob


def git(repo, *args, check=True):
    return subprocess.run(
        ["git", "-C", str(repo),
         "-c", "user.email=fleet-test@example.com",
         "-c", "user.name=Fleet Test",
         "-c", "commit.gpgsign=false", *args],
        check=check, capture_output=True, text=True,
    )


def init_repo(path):
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main", str(path)], check=True, capture_output=True, text=True)
    git(path, "config", "user.email", "fleet-test@example.com")
    git(path, "config", "user.name", "Fleet Test")
    git(path, "config", "commit.gpgsign", "false")
    return path


def commit(path, name, content, message):
    file = path / name
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    git(path, "add", "--", name)
    git(path, "commit", "-m", message)


def publish(path, bare):
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(bare)],
        check=True, capture_output=True, text=True,
    )
    git(path, "remote", "add", "origin", str(bare))
    git(path, "push", "-u", "origin", "main")


def fingerprint(path):
    rows = []
    for dirpath, dirnames, filenames in os.walk(path):
        dirnames.sort()
        for name in sorted(filenames):
            file = Path(dirpath) / name
            rel = str(file.relative_to(path))
            if file.is_symlink():
                rows.append((rel, "link", os.readlink(file)))
            else:
                rows.append((rel, "file", file.read_bytes()))
    return rows


def run_script(roots, *, shell="sh", depth=5, home=None):
    args = [shell, "-s", "--", "--depth", str(depth), "--"]
    for mode, path in roots:
        args.extend([mode, str(path)])
    env = os.environ.copy()
    if home is not None:
        env["HOME"] = str(home)
    return subprocess.run(args, input=SCRIPT.read_bytes(), capture_output=True, check=False, env=env)


def scanned(roots, **kwargs):
    result = run_script(roots, **kwargs)
    assert result.returncode == 0, result.stderr.decode()
    found, repos, works, warnings = deprovision.interpret(
        deprovision.parse_records(result.stdout), location="host", instance=None,
    )
    return found, repos, works, deprovision.finish_scan(found, warnings)


def by_suffix(repos, suffix):
    matches = [repo for repo in repos if repo["path"].endswith(suffix)]
    assert len(matches) == 1, [repo["path"] for repo in repos]
    return matches[0]


def test_record_stream_round_trip():
    blob = b"".join([
        encode("ROOT", "scanned", "work", "/tmp/code"),
        encode("REPO", "/tmp/code/app"),
        encode("STAGED", "M src/app.py"),
        encode("UNSTAGED", "M README"),
        encode("UNTRACKED", "café.txt"),
        encode("UNPUSHED", "main", "2", "no"),
        encode("COMMIT", "abc", "first"),
        encode("COMMIT", "def", "second"),
        encode("NO_REMOTE", "wip"),
        encode("STASH", "stash@{0}: saved"),
        encode("WARN", "cannot list stashes in /tmp/code/app"),
        encode("REPO_END"),
        encode("WORK", "/tmp/code/scratch", "pyproject.toml,Makefile"),
        encode("DONE"),
    ])
    found, repos, works, warnings = deprovision.interpret(
        deprovision.parse_records(blob), location="host", instance=None,
    )
    assert found == [{
        "path": "/tmp/code", "mode": "work", "state": "scanned",
        "location": "host", "instance": None,
    }]
    repo = repos[0]
    assert repo["staged"] == ["M src/app.py"]
    assert repo["unstaged"] == ["M README"]
    assert repo["untracked"] == ["café.txt"]
    assert repo["unpushed"] == [{
        "branch": "main", "count": 2, "has_upstream": False,
        "commits": [{"sha": "abc", "subject": "first"}, {"sha": "def", "subject": "second"}],
    }]
    assert repo["branches_without_remote"] == ["wip"]
    assert repo["stashes"] == ["stash@{0}: saved"]
    assert repo["warnings"] == ["cannot list stashes in /tmp/code/app"]
    assert repo["needs_attention"] is True
    assert works[0]["markers"] == ["pyproject.toml", "Makefile"]
    assert warnings == []


def test_truncated_or_unknown_records_fail_closed():
    with pytest.raises(FleetError, match="truncated"):
        deprovision.parse_records(b"REPO\n1\n5\n/tmp")
    with pytest.raises(FleetError, match="invalid record"):
        deprovision.parse_records(encode("DONE") + b"NOPE\n0\n")
    with pytest.raises(FleetError, match="truncated"):
        deprovision.interpret(
            deprovision.parse_records(encode("REPO", "/tmp/a")), location="host", instance=None,
        )


def test_scan_script_is_read_only():
    text = SCRIPT.read_text()
    called = set(re.findall(r"\bgit_ro\s+([a-z-]+)", text))
    assert called <= {
        "diff-index", "diff-files", "ls-files", "for-each-ref", "rev-list",
        "log", "stash", "submodule", "symbolic-ref", "rev-parse",
    }
    assert re.search(r"git_ro stash list\b", text)
    for forbidden in (
        "git push", "git reset", "git clean", "git commit", "git fetch", "git pull",
        "git checkout", "git switch", "git restore", "git merge", "git rebase",
        "git clone", "git init", "git add", "git rm", "git config", "git status",
        "stash push", "stash drop", "stash pop", "stash apply", "stash clear",
        "mktemp", "rm -",
    ):
        assert forbidden not in text
    assert ">>" not in text


def test_shellcheck_accepts_the_scan_script():
    shellcheck = shutil.which("shellcheck")
    if not shellcheck:
        pytest.skip("shellcheck is not installed")
    result = subprocess.run(
        [shellcheck, "-s", "sh", str(SCRIPT)], capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_roots_cover_the_admin_home_and_factory():
    roots = deprovision.DEFAULT_HOST_ROOTS
    assert ("work", "~/code") in roots and ("git", "~") in roots
    assert ("git", "/var/lib/fleet/factory") in roots and ("git", "/var/lib/fleet") in roots
    guest = deprovision.DEFAULT_GUEST_ROOTS
    assert ("work", "/home") in guest and ("git", "/var/lib/fleet/factory") in guest


@pytest.mark.parametrize("shell", ["sh", "dash"])
def test_each_dirty_state(tmp_path, shell):
    root = tmp_path / "workspace"
    root.mkdir()
    bares = tmp_path / "bares"
    outside = tmp_path / "outside-repo"

    clean = init_repo(root / "clean")
    commit(clean, "README", "base\n", "base")
    publish(clean, bares / "clean.git")

    staged = init_repo(root / "staged")
    commit(staged, "README", "base\n", "base")
    (staged / "README").write_text("base\nstaged\n")
    git(staged, "add", "--", "README")

    unstaged = init_repo(root / "unstaged")
    commit(unstaged, "README", "base\n", "base")
    (unstaged / "README").write_text("base\nchanged\n")

    untracked = init_repo(root / "untracked")
    commit(untracked, ".gitignore", "*.log\n", "ignore logs")
    (untracked / "noise.log").write_text("ignored\n")
    (untracked / "keep.txt").write_text("visible\n")
    (untracked / "café.txt").write_text("unicode\n")

    unpushed = init_repo(root / "unpushed")
    commit(unpushed, "README", "base\n", "base")
    publish(unpushed, bares / "unpushed.git")
    commit(unpushed, "README", "base\nmore\n", "local only")

    no_remote = init_repo(root / "no-remote")
    commit(no_remote, "README", "base\n", "base")
    publish(no_remote, bares / "no-remote.git")
    git(no_remote, "branch", "experiment")

    stashed = init_repo(root / "stashed")
    commit(stashed, "README", "base\n", "base")
    publish(stashed, bares / "stashed.git")
    (stashed / "README").write_text("base\nstash me\n")
    git(stashed, "stash", "push", "-m", "saved work")

    detached = init_repo(root / "detached")
    commit(detached, "README", "base\n", "base")
    publish(detached, bares / "detached.git")
    git(detached, "checkout", "--detach")
    commit(detached, "README", "base\ndetached\n", "only on HEAD")

    behind = init_repo(root / "behind")
    commit(behind, "README", "base\n", "base")
    behind_bare = bares / "behind.git"
    publish(behind, behind_bare)
    other = tmp_path / "behind-other"
    subprocess.run(["git", "clone", str(behind_bare), str(other)], check=True, capture_output=True, text=True)
    commit(other, "README", "base\nfrom other\n", "elsewhere")
    git(other, "push", "origin", "HEAD")

    project = root / "scratch-project"
    project.mkdir()
    (project / "pyproject.toml").write_text("[project]\nname = 'scratch'\n")
    notes = root / "notes"
    notes.mkdir()
    (notes / "notes.txt").write_text("just notes\n")
    hidden = root / "node_modules" / "pkg"
    hidden.mkdir(parents=True)
    (hidden / "pyproject.toml").write_text("[project]\nname = 'hidden'\n")
    init_repo(outside)
    commit(outside, "README", "outside\n", "outside")
    (root / "linked").symlink_to(outside, target_is_directory=True)

    container = root / "container"
    container.mkdir()
    (container / "Makefile").write_text("all:\n\ttrue\n")
    nested = init_repo(container / "nested")
    commit(nested, "README", "nested\n", "nested")
    publish(nested, bares / "nested.git")

    spaced = init_repo(root / "my repo")
    commit(spaced, "README", "space\n", "space")
    (spaced / "a file.txt").write_text("loose\n")

    watched = [clean, staged, unstaged, untracked, unpushed, no_remote, stashed, detached, behind, nested, spaced]
    before = {str(path): fingerprint(path) for path in watched}

    found, repos, works, warnings = scanned(
        [("work", root), ("git", tmp_path / "missing")], shell=shell,
    )

    assert before == {str(path): fingerprint(path) for path in watched}
    assert warnings == []
    assert any(item["state"] == "absent" and item["path"].endswith("/missing") for item in found)

    assert not by_suffix(repos, "/clean")["needs_attention"]
    assert not by_suffix(repos, "/behind")["needs_attention"]
    assert not by_suffix(repos, "/container/nested")["needs_attention"]

    staged_repo = by_suffix(repos, "/staged")
    assert staged_repo["needs_attention"]
    assert any("README" in item for item in staged_repo["staged"])
    assert staged_repo["unstaged"] == []
    assert staged_repo["untracked"] == []

    unstaged_repo = by_suffix(repos, "/unstaged")
    assert any("README" in item for item in unstaged_repo["unstaged"])
    assert unstaged_repo["staged"] == []

    untracked_repo = by_suffix(repos, "/untracked")
    assert any("keep.txt" in item for item in untracked_repo["untracked"])
    assert any("café.txt" in item for item in untracked_repo["untracked"])
    assert not any("noise.log" in item for item in untracked_repo["untracked"])

    ahead = by_suffix(repos, "/unpushed")
    assert ahead["unpushed"][0]["branch"] == "main"
    assert ahead["unpushed"][0]["count"] >= 1
    assert ahead["unpushed"][0]["has_upstream"] is True
    assert ahead["unpushed"][0]["commits"]
    assert ahead["branches_without_remote"] == []

    local_only = by_suffix(repos, "/no-remote")
    assert local_only["branches_without_remote"] == ["experiment"]
    assert local_only["unpushed"] == []

    assert any("saved work" in item for item in by_suffix(repos, "/stashed")["stashes"])
    detached_repo = by_suffix(repos, "/detached")
    assert any(group["branch"] == "HEAD" and group["count"] >= 1 for group in detached_repo["unpushed"])
    assert "main" not in detached_repo["branches_without_remote"]

    assert any("a file.txt" in item for item in by_suffix(repos, "/my repo")["untracked"])
    assert any(item["path"].endswith("/scratch-project") and "pyproject.toml" in item["markers"] for item in works)
    assert not any(item["path"].endswith("/notes") or item["path"].endswith("/container") for item in works)
    assert not any("node_modules" in item["path"] or "outside-repo" in item["path"] for item in works)
    assert not any("outside-repo" in repo["path"] for repo in repos)


def test_newline_in_a_filename_does_not_report_clean(tmp_path):
    repo = init_repo(tmp_path / "newline")
    commit(repo, "README", "base\n", "base")
    (repo / "a\nb.txt").write_text("odd\n")
    result = run_script([("git", tmp_path)])
    if result.returncode != 0:
        return
    try:
        found, repos, works, warnings = deprovision.interpret(
            deprovision.parse_records(result.stdout), location="host", instance=None,
        )
    except FleetError:
        return
    warnings = deprovision.finish_scan(found, warnings)
    assert warnings or works or by_suffix(repos, "/newline")["needs_attention"]


def test_depth_stops_the_walk(tmp_path):
    repo = init_repo(tmp_path / "a" / "b" / "c" / "repo")
    commit(repo, "README", "deep\n", "deep")
    _, shallow, _, _ = scanned([("git", tmp_path)], depth=1)
    assert shallow == []
    _, deep, _, _ = scanned([("git", tmp_path)], depth=4)
    assert any(item["path"].endswith("/repo") for item in deep)


def test_unreadable_directory_is_not_clean(tmp_path):
    root = tmp_path / "work"
    secret = root / "secret"
    secret.mkdir(parents=True)
    (secret / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    secret.chmod(0)
    try:
        _, _, works, warnings = scanned([("work", root)])
    finally:
        secret.chmod(0o755)
    assert any("secret" in warning for warning in warnings)
    assert not any(item["path"].endswith("/secret") for item in works)


def test_tilde_uses_the_remote_home(tmp_path):
    home = tmp_path / "home"
    repo = init_repo(home / "code" / "app")
    commit(repo, "README", "home\n", "home")
    found, repos, _, warnings = scanned(
        [("work", "~/code"), ("work", "~/missing")], home=home,
    )
    assert warnings == []
    assert any(item["state"] == "scanned" and item["path"].endswith("/code") for item in found)
    assert any(item["state"] == "absent" for item in found)
    assert by_suffix(repos, "/app")["path"].startswith(str(home))


def test_dirty_submodule(tmp_path):
    parent = init_repo(tmp_path / "parent")
    child = init_repo(tmp_path / "child")
    commit(child, "README", "child\n", "child")
    commit(parent, "README", "parent\n", "parent")
    git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "--", str(child), "nested")
    (parent / "nested" / "README").write_text("child\ndirty\n")
    _, repos, _, _ = scanned([("git", tmp_path / "parent")])
    nested = by_suffix(repos, "/nested")
    assert nested["needs_attention"]
    assert nested["unstaged"]


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "fleet.toml"
    monkeypatch.setenv("FLEET_CONFIG", str(path))
    monkeypatch.delenv("FLEET_ROOT", raising=False)
    inventory = Inventory(path)
    inventory.set_host(Host("mac", "lima"))
    inventory.set_host(Host("linux", "incus", "host.example", "operator"))
    return inventory


def test_cli_clean_and_dirty_exit_codes(tmp_path, config, monkeypatch):
    clean_root = tmp_path / "clean-root"
    repo = init_repo(clean_root / "factory")
    commit(repo, "README", "base\n", "base")
    publish(repo, tmp_path / "factory.git")
    monkeypatch.setattr(deprovision, "DEFAULT_HOST_ROOTS", (("work", str(clean_root)),))
    clean = CliRunner().invoke(cli, ["deprovision", "mac", "--no-incus"])
    assert clean.exit_code == 0, clean.output
    assert clean.output.rstrip().endswith("Clean to proceed.")
    assert "does not fetch or change the host" in clean.output
    document = CliRunner().invoke(cli, ["deprovision", "mac", "--no-incus", "--json"])
    assert document.exit_code == 0, document.output
    payload = json.loads(document.output)
    assert payload["clean"] is True and payload["read_only"] is True and payload["fetched"] is False
    assert payload["command"] == "deprovision"
    assert "Clean to proceed." not in document.output

    dirty_root = tmp_path / "dirty-root"
    dirty_repo = init_repo(dirty_root / "app")
    commit(dirty_repo, "README", "base\n", "base")
    (dirty_repo / "README").write_text("base\ndirty\n")
    monkeypatch.setattr(deprovision, "DEFAULT_HOST_ROOTS", (("work", str(dirty_root)),))
    dirty = CliRunner().invoke(cli, ["deprovision", "mac", "--no-incus"])
    assert dirty.exit_code == 1, dirty.output
    assert "Clean to proceed." not in dirty.output
    assert "Stop. Work on this host still needs attention." in dirty.output
    assert "README" in dirty.output
    body = json.loads(CliRunner().invoke(cli, ["deprovision", "mac", "--no-incus", "--json"]).output)
    assert body["clean"] is False
    assert body["repositories"][0]["needs_attention"] is True


def test_relative_root_does_not_contact_the_host(config, monkeypatch):
    monkeypatch.setattr(deprovision, "probe", lambda *args, **kwargs: pytest.fail("contacted a host"))
    result = CliRunner().invoke(cli, ["deprovision", "linux", "--root", "relative", "--no-incus"])
    assert result.exit_code != 0
    assert "search root" in result.output


def test_remote_scan_keeps_strict_host_key_checking(config, monkeypatch):
    monkeypatch.setattr(runner, "client_algorithms", lambda binary: ("ssh-ed25519", "mlkem768x25519-sha256"))
    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=b"DONE\n0\n", stderr=b"")

    monkeypatch.setattr(runner.subprocess, "run", fake_run)
    result = CliRunner().invoke(cli, ["deprovision", "linux", "--no-incus"])
    assert calls, result.output
    argv, kwargs = calls[0]
    assert "StrictHostKeyChecking=yes" in argv
    assert "StrictHostKeyChecking=no" not in argv
    assert "UserKnownHostsFile=/dev/null" not in " ".join(argv)
    assert "BatchMode=yes" in argv
    assert "PreferredAuthentications=publickey" in argv
    assert kwargs["text"] is False
    assert b"diff-index" in kwargs["input"]
    for forbidden in (b"git push", b"git reset", b"git clean", b"git fetch", b"stash push"):
        assert forbidden not in kwargs["input"]
    assert "sh -s" in argv[-1]
    assert "Clean to proceed." not in result.output


def test_configured_roots_are_added_to_the_defaults(config, monkeypatch):
    config.set_host(Host(
        "linux", "incus", "host.example", "operator", search_roots=("~/extra",),
    ))
    calls = []

    def fake_probe(host, command, **kwargs):
        calls.append(command)
        return encode("ROOT", "scanned", "git", "/home/operator") + encode("DONE")

    monkeypatch.setattr(deprovision, "probe", fake_probe)
    result = CliRunner().invoke(cli, [
        "deprovision", "linux", "--no-incus", "--root", "/srv/more", "--depth", "3",
    ])
    assert result.exit_code == 0, result.output
    command = calls[0]
    assert command[:5] == ["sh", "-s", "--", "--depth", "3"]
    assert "work" in command and "~/code" in command and "~/extra" in command
    assert "/srv/more" in command and "/var/lib/fleet/factory" in command and "~" in command
    assert result.output.rstrip().endswith("Clean to proceed.")


def test_incus_scans_only_running_instances(config, monkeypatch):
    calls = []

    def fake_probe(host, command, **kwargs):
        calls.append(list(command))
        if command[:3] == ["sh", "-c", "command -v incus >/dev/null"]:
            return ""
        if command[:2] == ["sh", "-s"]:
            return encode("ROOT", "scanned", "git", "/home/operator") + encode("DONE")
        if command[0] == "sudo" and "list" in command:
            assert host.project in command
            return json.dumps([
                {"name": "orca", "status": "Running"},
                {"name": "old", "status": "Stopped"},
                {"name": "bad;name", "status": "Running"},
            ])
        if "exec" in command:
            assert command[command.index("exec") + 1] == "orca"
            assert "--force-noninteractive" in command
            assert "--disable-stdin" not in command
            assert "-T" not in command
            assert "/home" in command and "/var/lib/fleet/factory" in command
            assert b"diff-index" in kwargs["stdin"].encode()
            return encode("ROOT", "scanned", "work", "/home") + encode("DONE")
        raise AssertionError(command)

    monkeypatch.setattr(deprovision, "probe", fake_probe)
    monkeypatch.setattr(deprovision, "DEFAULT_HOST_ROOTS", (("git", "/home/operator"),))
    result = CliRunner().invoke(cli, ["deprovision", "linux"])
    assert result.exit_code == 1, result.output
    assert "Clean to proceed." not in result.output
    assert "old" in result.output
    assert "bad;name" not in " ".join(" ".join(call) for call in calls if "exec" in call)
    assert any("exec" in call and "orca" in call for call in calls)


def test_no_incus_skips_instances_and_auto_skips_a_missing_binary(config, monkeypatch):
    calls = []

    def host_only(host, command, **kwargs):
        calls.append(command)
        if command[:3] == ["sh", "-c", "command -v incus >/dev/null"]:
            raise AssertionError("incus was probed despite --no-incus")
        return encode("ROOT", "scanned", "git", "/home/operator") + encode("DONE")

    monkeypatch.setattr(deprovision, "probe", host_only)
    monkeypatch.setattr(deprovision, "DEFAULT_HOST_ROOTS", (("git", "/home/operator"),))
    skipped = CliRunner().invoke(cli, ["deprovision", "linux", "--no-incus"])
    assert skipped.exit_code == 0, skipped.output
    assert "Clean to proceed." in skipped.output
    assert "--no-incus" in skipped.output

    def missing(host, command, **kwargs):
        if command[:3] == ["sh", "-c", "command -v incus >/dev/null"]:
            raise FleetError(f"cannot query {host.name} (exit 1)")
        return encode("ROOT", "scanned", "git", "/home/operator") + encode("DONE")

    monkeypatch.setattr(deprovision, "probe", missing)
    auto = CliRunner().invoke(cli, ["deprovision", "linux"])
    assert auto.exit_code == 0, auto.output
    assert "not installed" in auto.output
    assert auto.output.rstrip().endswith("Clean to proceed.")
    required = CliRunner().invoke(cli, ["deprovision", "linux", "--incus"])
    assert required.exit_code == 1
    assert "Clean to proceed." not in required.output
    both = CliRunner().invoke(cli, ["deprovision", "linux", "--incus", "--no-incus"])
    assert both.exit_code != 0


def test_search_roots_round_trip_and_reject_relative_paths(tmp_path):
    inventory = Inventory(tmp_path / "fleet.toml")
    inventory.set_host(Host(
        "linux", "incus", "host.example", "operator", search_roots=("~/extra", "/srv/work"),
    ))
    assert Inventory(inventory.path).host("linux").search_roots == ("~/extra", "/srv/work")
    inventory.set_host(Host("linux", "incus", "host.example", "operator"))
    assert "search_roots" not in inventory.path.read_text()
    with pytest.raises(FleetError, match="search root"):
        Host("linux", "incus", "host.example", "operator", search_roots=("relative",))
    with pytest.raises(FleetError, match="search root"):
        Host("linux", "incus", "host.example", "operator", search_roots=("~/bad\npath",))
    with pytest.raises(FleetError, match="array"):
        Host("linux", "incus", "host.example", "operator", search_roots="~/code")


def test_example_inventory_documents_search_roots_without_setting_one():
    text = (ROOT / "fleet.toml.example").read_text()
    assert "search_roots" in text
    assert re.search(r"^search_roots\s*=", text, re.M) is None


def test_runbooks_put_deprovision_first():
    ubuntu = (ROOT / "docs/ubuntu.md").read_text()
    operations = (ROOT / "docs/operations.md").read_text()
    readme = (ROOT / "README.md").read_text()
    wipe = ubuntu.split("## Wipe and rebuild", 1)[1]
    assert wipe.find("fleet deprovision") < wipe.find("fleet ubuntu autoinstall")
    assert "Clean to proceed." in wipe
    assert "fleet deprovision" in operations.split("## Rebuild the host", 1)[1].split("##", 1)[0]
    assert "fleet deprovision" in operations.split("## Replace the NixOS host with Ubuntu", 1)[1]
    assert "fleet deprovision" in readme
