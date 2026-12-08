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


def test_policy_prefers_post_quantum_signatures_and_has_no_classical_key_exchange():
    assert ALGORITHMS[0] == "ssh-mldsa44-ed25519"
    assert set(ALGORITHMS) == {"ssh-mldsa44-ed25519", "ssh-ed25519"}
    assert POLICY["kexAlgorithms"]
    assert all(name.startswith(("mlkem768", "sntrup761")) for name in POLICY["kexAlgorithms"])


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
