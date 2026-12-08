"""Exercise bootstrap orchestration without root, a live host, or infrastructure writes."""

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("bootstrap", ROOT / "scripts/bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def source_fixture(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    for name in bootstrap.PUBLIC_INPUTS:
        target = source / name
        if name.endswith(".nix") or name.endswith(".lock"):
            target.write_text("{}")
        else:
            target.mkdir()
    incus = source / "infra/incus"
    incus.mkdir()
    (incus / "main.tf").write_text("# synthetic")
    (incus / ".terraform.lock.hcl").write_text("# synthetic lock")
    return source


def test_dry_run_does_not_inspect_or_change_host(tmp_path):
    state = tmp_path / "must-not-exist"
    result = subprocess.run([
        sys.executable, str(ROOT / "scripts/bootstrap.py"),
        "--source", str(ROOT), "--state-dir", str(state), "--dry-run",
    ], capture_output=True, text=True)
    assert result.returncode == 0
    assert "not a live installer" in result.stdout
    assert not state.exists()


def test_nix_launcher_keeps_script_and_supporting_files_together():
    flake = (ROOT / "flake.nix").read_text()
    assert '${self.outPath}/scripts/bootstrap.py --source ${self.outPath} "$@"' in flake
    assert "${./scripts/bootstrap.py}" not in flake
    assert "${bootstrap}/bin/fleet-bootstrap --dry-run" in flake


def test_bridge_selection_avoids_current_networks():
    assert bootstrap.select_bridge([{"dst": "10.73.0.0/16"}, {"dst": "default"}]) == "10.74.0.1/24"
    with pytest.raises(ValueError, match="No candidate"):
        bootstrap.select_bridge([{"dst": "10.0.0.0/8"}])


def test_private_files_are_created_once_and_never_replaced(tmp_path):
    path = tmp_path / "host-settings.json"
    bootstrap.create_once(path, "first\n")
    assert path.stat().st_mode & 0o777 == 0o600
    bootstrap.create_once(path, "second\n")
    assert path.read_text() == "first\n"
    assert [item.name for item in tmp_path.iterdir()] == ["host-settings.json"]


def test_private_directory_rejects_symlink(tmp_path):
    target = tmp_path / "target"
    target.mkdir()
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError, match="symlinks"):
        bootstrap.private_directory(link)


@pytest.mark.parametrize("algorithm", ["ssh-mldsa44-ed25519", "ssh-ed25519"])
def test_public_key_can_be_pasted_without_copying_a_file(tmp_path, monkeypatch, algorithm):
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    key = f"{algorithm} AAAA synthetic-unit-fixture"
    monkeypatch.setattr("builtins.input", lambda _: key)
    monkeypatch.setattr(bootstrap, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    assert bootstrap.authorized_keys("operator", str(tmp_path / "missing")) == [key]


def test_private_key_paste_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    monkeypatch.setattr("builtins.input", lambda _: "-----BEGIN OPENSSH PRIVATE KEY-----")
    with pytest.raises(ValueError, match="Only a public key"):
        bootstrap.authorized_keys("operator", str(tmp_path / "missing"))


@pytest.mark.parametrize("algorithm", [
    "sk-ssh-ed25519@openssh.com", "ssh-mldsa44-ed25519@openssh.com", "ssh-rsa",
    "ecdsa-sha2-nistp256", "ssh-ed25519-cert-v01@openssh.com",
])
def test_admin_keys_outside_the_policy_are_rejected(algorithm):
    with pytest.raises(ValueError, match="Administrator keys must be"):
        bootstrap.validate_admin_keys([f"{algorithm} AAAA synthetic"])


def test_admin_key_with_authorized_keys_options_is_rejected():
    with pytest.raises(ValueError, match="Administrator keys must be"):
        bootstrap.validate_admin_keys(['command="/bin/sh" ssh-ed25519 AAAA synthetic'])


def test_host_adoption_keeps_only_policy_keys_from_existing_authorized_keys(tmp_path, monkeypatch):
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda _: SimpleNamespace(pw_dir=str(tmp_path)))
    monkeypatch.setattr(bootstrap, "run", lambda *a, **k: SimpleNamespace(returncode=0))
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("usable keys were already present"))
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh/authorized_keys").write_text(
        "ssh-rsa AAAA old\nssh-ed25519 AAAA interim\nsk-ssh-ed25519@openssh.com AAAA token\n"
        "ssh-mldsa44-ed25519 AAAA hybrid\n"
    )
    assert bootstrap.authorized_keys("operator", None) == [
        "ssh-ed25519 AAAA interim", "ssh-mldsa44-ed25519 AAAA hybrid",
    ]


def test_source_snapshot_excludes_private_runtime_files(tmp_path):
    source = source_fixture(tmp_path)
    (source / "infra/incus/private.tfvars").write_text("SECRET")
    (source / "infra/incus/.terraform").mkdir()
    (source / "services/.env").write_text("SECRET")
    state = tmp_path / "state"
    state.mkdir()
    snapshot = bootstrap.snapshot(source, state)
    assert (snapshot / "infra/incus/main.tf").exists()
    assert not (snapshot / "infra/incus/private.tfvars").exists()
    assert not (snapshot / "infra/incus/.terraform").exists()
    assert not (snapshot / "services/.env").exists()
    assert bootstrap.snapshot(source, state) == snapshot


def test_command_failure_stops_orchestration(monkeypatch):
    monkeypatch.setattr(bootstrap.subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=7))
    with pytest.raises(RuntimeError, match="no later phase"):
        bootstrap.run(["synthetic-command"])


def test_current_source_pointer_preserves_operator_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    bootstrap.record_current(source, tmp_path)
    assert (tmp_path / "current").resolve() == source
    (tmp_path / "current").unlink()
    (tmp_path / "current").write_text("operator work")
    with pytest.raises(ValueError, match="Refusing"):
        bootstrap.record_current(source, tmp_path)
    assert (tmp_path / "current").read_text() == "operator work"


@pytest.fixture
def orchestration(tmp_path, monkeypatch):
    source = source_fixture(tmp_path)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    private = state / "private"
    private.mkdir(mode=0o700)
    (private / "infra.tfvars.json").write_text("{}")
    calls = []
    scenario = {
        "plan_code": 2, "guest_current": "/nix/store/desired", "decline": None,
        "identity": {"DNSName": "orca.example.ts.net.", "TailscaleIPs": ["100.64.0.7"]},
    }

    def fake_run(command, **kwargs):
        command = [str(item) for item in command]
        calls.append(command)
        stdout, returncode = "", 0
        if command[-3:] == ["tailscale", "status", "--json"]:
            stdout = json.dumps({"BackendState": "Running", "Self": scenario["identity"]})
        elif command[:3] == ["nix", "eval", "--raw"]:
            stdout = "/nix/store/desired"
        elif "readlink" in command:
            stdout = scenario["guest_current"]
        elif "plan" in command:
            returncode = scenario["plan_code"]
        return SimpleNamespace(stdout=stdout, returncode=returncode)

    monkeypatch.setattr(bootstrap, "run", fake_run)
    monkeypatch.setattr(bootstrap, "approve", lambda text: not (
        scenario["decline"] and text.startswith(scenario["decline"])
    ))
    return source, state, private, calls, scenario


def checked_guest(calls):
    return any(call[-2:] == ["fleet-orca", "check"] for call in calls)


def test_orchestrates_provisioning_without_mutating_source(orchestration, capsys):
    source, state, private, calls, _ = orchestration
    before = sorted(str(path.relative_to(source)) for path in source.rglob("*"))
    bootstrap.converge(source, state, private)
    assert any("apply" in call for call in calls)
    assert checked_guest(calls)
    assert (state / "tofu/work" / source.name / "main.tf").exists()
    assert before == sorted(str(path.relative_to(source)) for path in source.rglob("*"))
    assert not any("fleet-orca-update" in item for call in calls for item in call)
    # Bootstrap explains pairing; it never mints or prints the credential itself.
    assert "fleet-orca cli pair --address orca.example.ts.net" in capsys.readouterr().out
    assert not any("pair" in call for call in calls)


def test_pairing_address_falls_back_to_the_tailnet_ip(orchestration, capsys):
    source, state, private, _, scenario = orchestration
    scenario["identity"] = {"DNSName": "", "TailscaleIPs": ["100.64.0.7"]}
    bootstrap.converge(source, state, private)
    assert "pair --address 100.64.0.7" in capsys.readouterr().out


def test_guest_without_a_tailnet_address_is_not_reported_ready(orchestration):
    source, state, private, calls, scenario = orchestration
    scenario["identity"] = {}
    with pytest.raises(ValueError, match="no Tailscale address"):
        bootstrap.converge(source, state, private)
    assert not checked_guest(calls)


def test_declined_host_activation_never_provisions(orchestration):
    source, state, private, calls, scenario = orchestration
    scenario["decline"] = "Activate"
    with pytest.raises(ValueError, match="activation declined"):
        bootstrap.converge(source, state, private)
    assert not any(call[0] == "tofu" for call in calls)


def test_declined_plan_never_applies_or_configures_guest(orchestration):
    source, state, private, calls, scenario = orchestration
    scenario["decline"] = "Apply"
    with pytest.raises(ValueError, match="apply declined"):
        bootstrap.converge(source, state, private)
    assert not any("apply" in call for call in calls)
    assert not checked_guest(calls)


def test_no_change_plan_does_not_apply(orchestration):
    source, state, private, calls, scenario = orchestration
    scenario["plan_code"] = 0
    bootstrap.converge(source, state, private)
    assert not any("apply" in call for call in calls)


def test_existing_guest_update_requires_approval(orchestration):
    source, state, private, calls, scenario = orchestration
    scenario.update(guest_current="/nix/store/older", decline="Update")
    with pytest.raises(ValueError, match="Guest update declined"):
        bootstrap.converge(source, state, private)
    assert not any("fleet-orca-update" in item for call in calls for item in call)
