"""Real key generation/config parsing with the mise-managed client; no network listener."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / "services/ssh/policy.json").read_text())
spec = importlib.util.spec_from_file_location("ssh_bootstrap", ROOT / "scripts/bootstrap.py")
bootstrap = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bootstrap)


@pytest.fixture
def key(tmp_path):
    path = tmp_path / "ephemeral"
    subprocess.run([
        "ssh-keygen", "-q", "-t", POLICY["keyType"], "-N", "", "-f", str(path),
    ], check=True, capture_output=True)
    return path


def test_generated_final_hybrid_key_passes_bootstrap(key):
    public = key.with_suffix(".pub").read_text().strip()
    assert public.startswith(POLICY["publicKeyAlgorithm"] + " ")
    bootstrap.validate_admin_keys([public])


def test_malformed_final_key_is_not_accepted():
    with pytest.raises(RuntimeError):
        bootstrap.validate_admin_keys(["ssh-mldsa44-ed25519 AAAA malformed"])


def test_embedded_authorized_keys_lines_are_rejected(key):
    public = key.with_suffix(".pub").read_text().strip()
    with pytest.raises(ValueError, match="Strict post-quantum"):
        bootstrap.validate_admin_keys([public + "\n" + public])


def test_explicit_key_file_does_not_silently_discard_classical_keys(key, monkeypatch):
    public = key.with_suffix(".pub")
    public.write_text(public.read_text() + "ssh-ed25519 AAAA synthetic\n")
    monkeypatch.setattr(bootstrap.pwd, "getpwnam", lambda _: type("User", (), {"pw_dir": str(key.parent)})())
    monkeypatch.setattr("builtins.input", lambda _: pytest.fail("must reject the requested file"))
    with pytest.raises(ValueError, match="Strict post-quantum"):
        bootstrap.authorized_keys("operator", str(public))


def test_real_sshd_accepts_strict_policy(key, tmp_path):
    config = tmp_path / "sshd_config"
    config.write_text(
        f"HostKey {key}\n"
        "AuthenticationMethods publickey\n"
        "PubkeyAuthentication yes\n"
        "PasswordAuthentication no\n"
        "KbdInteractiveAuthentication no\n"
        "PermitEmptyPasswords no\n"
        "PermitRootLogin no\n"
        "AllowUsers operator\n"
        f"PubkeyAcceptedAlgorithms {POLICY['publicKeyAlgorithm']}\n"
        f"HostKeyAlgorithms {POLICY['publicKeyAlgorithm']}\n"
        f"KexAlgorithms {','.join(POLICY['kexAlgorithms'])}\n"
    )
    result = subprocess.run(["sshd", "-G", "-T", "-f", str(config)], check=True,
                            capture_output=True, text=True)
    effective = {}
    for line in result.stdout.splitlines():
        name, _, value = line.partition(" ")
        effective[name.lower()] = value
    assert effective["permitrootlogin"] == "no"
    assert effective["passwordauthentication"] == "no"
    assert effective["kbdinteractiveauthentication"] == "no"
    assert effective["authenticationmethods"] == "publickey"
    assert effective["pubkeyacceptedalgorithms"] == POLICY["publicKeyAlgorithm"]
    assert effective["hostkeyalgorithms"] == POLICY["publicKeyAlgorithm"]
    assert effective["kexalgorithms"].split(",") == POLICY["kexAlgorithms"]
