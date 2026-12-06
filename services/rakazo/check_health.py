"""Fail closed unless all expected Compose services are running/healthy or completed."""

import json
import sys


def check(text):
    try:
        rows = json.loads(text)
        if isinstance(rows, dict):
            rows = [rows]
    except json.JSONDecodeError:
        rows = [json.loads(line) for line in text.splitlines() if line.strip()]
    expected = {"postgres", "api", "worker", "web", "migrate", "data-init"}
    if not isinstance(rows, list) or {row.get("Service") for row in rows} != expected:
        raise ValueError("Expected exactly the six restricted Rakazo services.")
    for row in rows:
        name = row["Service"]
        if name in ("migrate", "data-init"):
            valid = row.get("State") == "exited" and row.get("ExitCode") == 0
        else:
            valid = row.get("State") == "running"
            if name != "web":
                valid = valid and row.get("Health") == "healthy"
        if not valid:
            raise ValueError(f"Rakazo service is not ready: {name}")


if __name__ == "__main__":
    try:
        check(sys.stdin.read())
    except (ValueError, TypeError, KeyError) as error:
        sys.exit(str(error))
