#!/usr/bin/env python3
"""Collect read-only hardware facts to an explicitly private file, never stdout."""

import argparse
import json
import os
import platform
import subprocess
from pathlib import Path


def commands(system: str) -> dict[str, list[str]]:
    if system == "Linux":
        return {
            "cpu": ["lscpu", "--json"],
            "memory": ["free", "--bytes"],
            "disks": ["lsblk", "--json", "--bytes", "--output",
                      "NAME,PATH,SIZE,MODEL,SERIAL,WWN,TYPE,FSTYPE,MOUNTPOINTS"],
            "network": ["ip", "-json", "address", "show"],
            "routes": ["ip", "-json", "route", "show"],
            "pci": ["lspci", "-nnk"],
            "firmware": ["dmidecode", "--type", "system,baseboard,bios,memory"],
            "virtualization": ["systemd-detect-virt"],
        }
    if system == "Darwin":
        return {
            "hardware": ["system_profiler", "SPHardwareDataType", "SPMemoryDataType",
                         "SPStorageDataType", "-json"],
            "disks": ["diskutil", "list", "-plist"],
            "network": ["ifconfig"],
        }
    raise ValueError("Hardware discovery currently supports Linux and macOS.")


def collect(system: str) -> dict:
    result = {"system": system, "architecture": platform.machine(), "facts": {}}
    for name, command in commands(system).items():
        try:
            run = subprocess.run(command, capture_output=True, text=True, timeout=30, check=False)
            # A missing optional command is recorded, not silently treated as complete.
            result["facts"][name] = {
                "exit_code": run.returncode, "stdout": run.stdout, "stderr": run.stderr,
            }
        except (OSError, subprocess.TimeoutExpired):
            result["facts"][name] = {"unavailable": True}
    return result


def write_private(path: Path, result: dict) -> None:
    # Require a pre-existing private directory; no accidentally public output folders.
    parent = path.parent.resolve(strict=True)
    if parent.stat().st_mode & 0o077:
        raise ValueError("Output directory must have mode 0700.")
    repository = Path(__file__).resolve().parent.parent
    if parent.is_relative_to(repository) and not parent.is_relative_to(repository / "private"):
        raise ValueError("Use an external private directory or the ignored private/ directory.")
    descriptor = os.open(parent / path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w") as stream:
        json.dump(result, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        write_private(args.output, collect(platform.system()))
    except (OSError, ValueError) as error:
        parser.exit(1, f"Discovery failed: {error}\n")
    print("Hardware inventory saved privately. Review missing facts before provisioning.")
