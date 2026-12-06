"""Set the private HTTPS origin without embedding it in a public Nix artifact."""

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit


def site_config(origin: str) -> str:
    parsed = urlsplit(origin)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or any(c.isspace() or c in "'\"$\\`#" for c in origin)
    ):
        raise ValueError("Expected an HTTPS origin without credentials, path or query.")
    # Evaluating port rejects malformed/non-numeric values.
    if parsed.port not in (None, 443):
        raise ValueError("Use the HTTPS service on port 443.")
    origin = origin.rstrip("/")
    return (
        f"WEB_ORIGIN={origin}\nBETTER_AUTH_URL={origin}\nAPI_URL={origin}\n"
        f"RAKAZO_HOST={parsed.hostname}\n"
    )


def configure(origin: str, directory: Path) -> None:
    content = site_config(origin)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".site.env.", dir=directory)
    temporary = Path(name)
    try:
        with os.fdopen(fd, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(directory / "site.env")
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    if os.geteuid() != 0 or len(sys.argv) != 2:
        sys.exit("Usage (as root): fleet-rakazo-configure https://your-private-hostname")
    try:
        configure(sys.argv[1], Path("/var/lib/rakazo"))
    except ValueError as error:
        sys.exit(str(error))
    print("Origin saved. Restart rakazo.service, then configure your HTTPS ingress.")
