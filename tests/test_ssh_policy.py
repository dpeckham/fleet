"""Real key generation/config parsing with the mise-managed client; no network listener."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / "services/ssh/policy.json").read_text())
ALGORITHMS = [entry["algorithm"] for entry in POLICY["signatures"]]
spec = importlib.util.spec_from_file_location("ssh_bootstrap", ROOT / "scripts/bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


def generate(key_type, path):
    subprocess.run([
        "ssh-keygen", "-q", "-t", key_type, "-N", "", "-f", str(path),
    ], check=True, capture_output=True)
    return path


@pytest.fixture(params=POLICY["signatures"], ids=lambda entry: entry["keyType"])
def signature(request):
    return request.param


@pytest.fixture
def key(signature, tmp_path):
    return generate(signature["keyType"], tmp_path / "ephemeral")


def test_policy_accepts_ed25519_and_mldsa_and_prefers_hybrid_key_exchange():
    assert "hostMinimumVersion" not in POLICY
    assert ALGORITHMS == ["ssh-mldsa44-ed25519", "ssh-ed25519"]
    assert POLICY["kexAlgorithms"] == [
        "mlkem768x25519-sha256",
        "sntrup761x25519-sha512",
        "sntrup761x25519-sha512@openssh.com",
    ]
    blob = json.dumps(POLICY).lower()
    for banned in ("ssh-rsa", "ssh-dss", "hmac-sha1", "hmac-md5", "arcfour", "3des", "diffie-hellman-group1"):
        assert banned not in blob


def test_docs_treat_ed25519_as_temporary_fleet_policy():
    docs = [
        ROOT / "docs/ssh.md", ROOT / "docs/ubuntu.md", ROOT / "README.md",
        ROOT / "docs/architecture.md", ROOT / "docs/macos.md", ROOT / "AGENTS.md",
    ]
    text = "\n".join(path.read_text() for path in docs)
    lowered = text.lower()
    assert "no classical" not in lowered
    assert "openssh gap" not in lowered
    assert "hostminimumversion" not in lowered
    assert "for now" in (ROOT / "docs/ssh.md").read_text().lower()
    assert "ssh-ed25519" in text and "ssh-mldsa44-ed25519" in text


def test_generated_policy_key_passes_bootstrap(signature, key):
    public = key.with_suffix(".pub").read_text().strip()
    assert public.startswith(signature["algorithm"] + " ")
    bootstrap.validate_admin_keys([public])


@pytest.mark.parametrize("algorithm", ALGORITHMS)
def test_malformed_policy_key_is_not_accepted(algorithm):
    with pytest.raises(RuntimeError):
        bootstrap.validate_admin_keys([f"{algorithm} AAAA malformed"])


def test_embedded_authorized_keys_lines_are_rejected(key):
    public = key.with_suffix(".pub").read_text().strip()
    with pytest.raises(ValueError, match="Administrator keys must be"):
        bootstrap.validate_admin_keys([public + "\n" + public])


def test_explicit_key_file_does_not_silently_discard_unaccepted_keys(key, monkeypatch):
    public = key.with_suffix(".pub")
    public.write_text(public.read_text() + "ssh-rsa AAAA synthetic\n")
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda _: type("User", (), {"pw_dir": str(key.parent)})())
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("must reject the requested file"))
    with pytest.raises(ValueError, match="Administrator keys must be"):
        bootstrap.authorized_keys("operator", str(public))


def test_real_sshd_accepts_policy(tmp_path):
    host_keys = [
        generate(entry["keyType"], tmp_path / f"host_{index}")
        for index, entry in enumerate(POLICY["signatures"])
    ]
    config = tmp_path / "sshd_config"
    config.write_text(
        "".join(f"HostKey {path}\n" for path in host_keys)
        + "AuthenticationMethods publickey\n"
        "PubkeyAuthentication yes\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "PermitEmptyPasswords no\n"
        "PermitRootLogin no\n"
        "AllowUsers operator\n"
        f"PubkeyAcceptedAlgorithms {','.join(ALGORITHMS)}\n"
        f"HostKeyAlgorithms {','.join(ALGORITHMS)}\n"
        f"KexAlgorithms {','.join(POLICY['kexAlgorithms'])}\n"
    )
    result = subprocess.run(["sshd", "-G", "-T", "-f", str(config)], check=True,
                            capture_output=True, text=True)
    effective = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition(" ")
        effective.setdefault(name.lower(), []).append(value)
    assert effective["permitrootlogin"] == ["no"]
    assert effective["passwordauthentication"] == ["no"]
    assert effective["kbdinteractiveauthentication"] == ["no"]
    assert effective["authenticationmethods"] == ["publickey"]
    assert effective["hostkey"] == [str(path) for path in host_keys]
    assert effective["pubkeyacceptedalgorithms"] == [",".join(ALGORITHMS)]
    assert effective["hostkeyalgorithms"] == [",".join(ALGORITHMS)]
    assert effective["kexalgorithms"] == [",".join(POLICY["kexAlgorithms"])]
