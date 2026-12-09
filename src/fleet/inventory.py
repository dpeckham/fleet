"""Private host/VM inventory. Application repositories and agent behavior live elsewhere."""

from __future__ import annotations

import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

import tomlkit

BACKENDS = ("incus", "lima")
# The first entry is the default for an inventory record that omits `os`.
OS_BY_BACKEND = {"incus": ("nixos", "ubuntu"), "lima": ("macos",)}
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,48}$")


def check_search_root(path):
    """A directory scanned on the host, never a value from this checkout."""
    if not isinstance(path, str) or not path or path.startswith("-"):
        raise FleetError("search root must be an absolute path or start with ~/")
    if any(char in path for char in "\n\r\x00"):
        raise FleetError("search root must be an absolute path or start with ~/")
    if path != "~" and not path.startswith("~/") and not path.startswith("/"):
        raise FleetError(f"search root {path!r} must be an absolute path or start with ~/")
    return path


class FleetError(Exception):
    """An operator-facing error, without a traceback."""


def check_name(kind, name):
    if not NAME_RE.fullmatch(name):
        raise FleetError(f"invalid {kind} name: use letters, digits, '-' and '_'")
    return name


def root_dir():
    return Path(os.environ.get("FLEET_ROOT", Path(__file__).resolve().parents[2]))


def config_path():
    return Path(os.environ.get("FLEET_CONFIG", root_dir() / "fleet.toml")).expanduser()


@dataclass
class Host:
    name: str
    backend: str
    address: str = "local"
    user: str = ""
    port: int = 22
    identity: str = ""
    project: str = "fleet-services"
    os: str = ""
    search_roots: tuple = ()

    def __post_init__(self):
        check_name("host", self.name)
        if self.backend not in BACKENDS:
            raise FleetError("host backend must be incus or lima")
        allowed = OS_BY_BACKEND[self.backend]
        if not self.os:
            self.os = allowed[0]
        elif self.os not in allowed:
            choices = " or ".join(allowed)
            raise FleetError(f"host os {self.os!r} is not valid for the {self.backend} backend; expected {choices}")
        if (
            not self.address or self.address.startswith("-")
            or any(c.isspace() for c in self.address)
            or not re.fullmatch(r"[A-Za-z0-9_.:-]+", self.address)
            or (self.user and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", self.user))
            or self.user == "root"
            or not isinstance(self.port, int) or not 1 <= self.port <= 65535
        ):
            raise FleetError("invalid host SSH connection")
        if self.local and (self.user or self.identity):
            raise FleetError("local hosts do not take SSH user/identity settings")
        check_name("project", self.project)
        roots = self.search_roots
        if isinstance(roots, str) or not isinstance(roots, (list, tuple)):
            raise FleetError("host search_roots must be an array of paths")
        self.search_roots = tuple(check_search_root(item) for item in roots)

    @property
    def local(self):
        return self.address == "local"


@dataclass
class VM:
    name: str
    host: str
    template: str = "infra/lima/service.yaml"
    autostart: str = "none"

    def __post_init__(self):
        check_name("VM", self.name)
        check_name("host", self.host)
        if self.autostart not in ("none", "login", "boot"):
            raise FleetError("VM autostart must be none, login or boot")

    @property
    def instance(self):
        return "fleet-" + self.name.lower().replace("_", "-")


class Inventory:
    def __init__(self, path=None):
        self.path = Path(path) if path else config_path()
        self.doc = tomlkit.document()
        if self.path.exists():
            if not self.path.is_file() or self.path.stat().st_mode & 0o077:
                raise FleetError("inventory must be a private regular file; use chmod 600")
            try:
                self.doc = tomlkit.parse(self.path.read_text())
            except tomlkit.exceptions.ParseError as error:
                raise FleetError("invalid fleet.toml syntax") from error
        if set(self.doc) - {"host", "vm"}:
            raise FleetError(
                "inventory supports only [host.*] and [vm.*]; back up old repo/agent-pool "
                "entries privately and migrate using fleet.toml.example"
            )

    def _entries(self, section, cls):
        try:
            return {
                name: cls(name=name, **data.unwrap())
                for name, data in self.doc.get(section, {}).items()
            }
        except (TypeError, AttributeError) as error:
            raise FleetError(f"invalid [{section}.*] fields; see fleet.toml.example") from error

    def hosts(self):
        return self._entries("host", Host)

    def vms(self):
        entries = self._entries("vm", VM)
        identities = [(vm.host, vm.instance) for vm in entries.values()]
        if len(set(identities)) != len(identities):
            raise FleetError("VM names normalize to the same instance on one host")
        return entries

    def host(self, name):
        if name not in self.hosts():
            raise FleetError(f"unknown host {name!r}; register it with 'fleet host add'")
        return self.hosts()[name]

    def vm(self, name):
        if name not in self.vms():
            raise FleetError(f"unknown VM {name!r}; register it with 'fleet vm add'")
        vm = self.vms()[name]
        host = self.host(vm.host)
        if host.backend != "lima":
            raise FleetError("Linux/Incus resource lifecycle belongs to OpenTofu, not 'fleet vm'")
        return host, vm

    def set_host(self, host):
        self._save("host", host.name, asdict(host))

    def set_vm(self, vm):
        if self.host(vm.host).backend != "lima":
            raise FleetError("use OpenTofu for Incus instances")
        for other in self.vms().values():
            if other.name != vm.name and (other.host, other.instance) == (vm.host, vm.instance):
                raise FleetError("VM names normalize to the same instance on one host")
        self._save("vm", vm.name, asdict(vm))

    def _save(self, section, name, values):
        if section not in self.doc:
            self.doc[section] = tomlkit.table(is_super_table=True)
        if name not in self.doc[section]:
            self.doc[section][name] = tomlkit.table()
        table = self.doc[section][name]
        for key, value in values.items():
            if key == "name":
                continue
            if key == "search_roots":
                if not value:
                    if key in table:
                        del table[key]
                    continue
                value = [check_search_root(item) for item in value]
            table[key] = value
        content = tomlkit.dumps(self.doc)
        if self.path.exists() and self.path.read_text() == content:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary = tempfile.mkstemp(prefix=".fleet-", dir=self.path.parent)
        try:
            with os.fdopen(fd, "w") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, self.path)
        finally:
            Path(temporary).unlink(missing_ok=True)
