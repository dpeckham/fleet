#!/usr/bin/env python3
"""Validate the actual upstream+overlay merge without starting containers."""

import base64
import hashlib
import json
import os
import subprocess
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def validate(model: dict, app_image: str) -> None:
    services = model["services"]
    expected = {"postgres", "data-init", "migrate", "api", "worker", "web"}
    if set(services) != expected:
        raise ValueError(f"Unexpected active services: {set(services) ^ expected}")
    for name, service in services.items():
        for mount in service.get("volumes", []):
            if mount.get("type") == "bind":
                raise ValueError(f"{name} has an unexpected host bind mount")
        for port in service.get("ports", []):
            if port.get("host_ip") != "127.0.0.1":
                raise ValueError(f"{name} has a non-loopback port")
    for name in ("api", "worker", "migrate", "web"):
        if services[name]["image"] != app_image:
            raise ValueError(f"{name} does not use the pinned application digest")
    for name in ("api", "worker"):
        env = services[name]["environment"]
        if env["SANDBOX_PROVIDER"] != "none" or env["MCP_STDIO_ENABLED"] != "false":
            raise ValueError(f"{name} can enable unintended execution")
        if "supervisor" in services[name].get("depends_on", {}):
            raise ValueError(f"{name} still depends on the computer supervisor")
    if services["api"]["environment"]["SIGNUPS_ENABLED"] != "false":
        raise ValueError("Unbounded registration must not be enabled")


def main() -> None:
    pin = json.loads((ROOT / "services/rakazo/upstream.json").read_text())
    url = (
        "https://raw.githubusercontent.com/elie222/rakazo/"
        f"{pin['commit']}/infra/compose/docker-compose.images.yml"
    )
    with urllib.request.urlopen(url, timeout=30) as response:
        content = response.read()
    digest = "sha256-" + base64.b64encode(hashlib.sha256(content).digest()).decode()
    if digest != pin["composeHash"]:
        raise ValueError("Upstream Compose content does not match its pinned hash")
    with tempfile.TemporaryDirectory(prefix="fleet-compose-") as temporary:
        directory = Path(temporary)
        source = directory / "compose.yaml"
        source.write_bytes(content)
        env = directory / "test.env"
        env.write_text("".join(f"{name}=synthetic-test-only\n" for name in (
            "POSTGRES_PASSWORD", "POSTGRES_APP_PASSWORD", "BETTER_AUTH_SECRET",
            "ENCRYPTION_KEY", "SCREEN_PROXY_SECRET", "SANDBOX_SUPERVISOR_TOKEN",
        )))
        # Do not accidentally pass laptop/CI model credentials into the test model.
        environment = {key: os.environ[key] for key in ("PATH", "HOME", "TMPDIR") if key in os.environ}
        result = subprocess.run([
            "docker-compose", "--project-name", "rakazo", "--project-directory", temporary,
            "--env-file", str(env), "-f", str(source),
            "-f", str(ROOT / "services/rakazo/compose.override.yaml"),
            "config", "--format", "json",
        ], env=environment, capture_output=True, text=True, check=True)
        validate(json.loads(result.stdout), pin["appImage"])
    print("Pinned Compose verified: six active services; no host binds; loopback ports; no computers.")


if __name__ == "__main__":
    main()
