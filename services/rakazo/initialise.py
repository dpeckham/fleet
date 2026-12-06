"""Generate application secrets once, at runtime, never inside the Nix store."""

import os
import secrets
from pathlib import Path

SECRET_NAMES = (
    "POSTGRES_PASSWORD",
    "POSTGRES_APP_PASSWORD",
    "BETTER_AUTH_SECRET",
    "ENCRYPTION_KEY",
    "SCREEN_PROXY_SECRET",
    "SANDBOX_SUPERVISOR_TOKEN",
)


def create_once(path: Path, content: str) -> None:
    """Publish a complete file atomically, without replacing an existing secret."""
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}")
    try:
        with open(temporary, "x", opener=lambda p, flags: os.open(p, flags, 0o600)) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def initialise(directory: Path) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    create_once(
        directory / "secrets.env",
        "".join(f"{name}={secrets.token_hex(32)}\n" for name in SECRET_NAMES),
    )
    create_once(
        directory / "site.env",
        "WEB_ORIGIN=http://127.0.0.1:5173\n"
        "BETTER_AUTH_URL=http://127.0.0.1:5173\n"
        "API_URL=http://127.0.0.1:5173\n"
        "RAKAZO_HOST=localhost\n",
    )
    for name in ("secrets.env", "site.env"):
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_mode & 0o077:
            raise ValueError(f"{name} must be a private regular file (mode 0600).")
    # Do not silently replace an empty/truncated secret file.
    values = {}
    for line in (directory / "secrets.env").read_text().splitlines():
        if line and not line.startswith("#"):
            name, separator, value = line.partition("=")
            if separator:
                values[name] = value
    if any(not values.get(name) for name in SECRET_NAMES):
        raise ValueError("Incomplete secrets.env; restore it from a private backup.")


if __name__ == "__main__":
    initialise(Path("/var/lib/rakazo"))
