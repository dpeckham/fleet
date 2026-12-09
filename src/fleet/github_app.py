"""Register the factory's GitHub Apps and keep their private keys in 1Password.

The factory acts on GitHub as two Apps, not as a person. One writes code and
opens pull requests. The other reviews and merges them. GitHub will not let the
author of a pull request approve it, so with a branch rule that requires an
approval the coder cannot merge its own work.

GitHub requires a person to confirm each registration in a browser. This module
does the rest: it builds the manifest, serves the page that hands it to GitHub,
receives GitHub's one-time code on a loopback address, exchanges it for the
App's private key, and stores that key in 1Password. The key is not printed. It
is written to a private file only if 1Password refuses it, because GitHub hands
it out exactly once.
"""

from __future__ import annotations

import hmac
import html
import json
import re
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

from . import onepassword
from .inventory import FleetError, root_dir
from .ubuntu import write_secret

GITHUB = "https://github.com"
API = "https://api.github.com"
DEFAULT_VAULT = "Factory"
# GitHub limits App names to 34 characters. Lower-case letters, digits and
# hyphens keep the name identical to the slug GitHub derives from it.
NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,33}")
CODE_RE = re.compile(r"[A-Za-z0-9_-]{1,200}")
REGISTRATION_TIMEOUT = 900


@dataclass(frozen=True)
class Role:
    description: str
    permissions: dict


# Both Apps need the same repository permissions: the reviewer merges, which
# GitHub counts as writing contents. What separates them is identity, and the
# narrower permissions the factory asks for on each token it mints. Neither App
# may change workflow files; that needs the separate "workflows" permission.
_REPOSITORY_PERMISSIONS = {
    "contents": "write",
    "pull_requests": "write",
    "issues": "write",
    "checks": "read",
    "statuses": "read",
    "actions": "read",
    "metadata": "read",
}
ROLES = {
    "coder": Role(
        "Writes code for the software factory: pushes branches and opens pull requests.",
        _REPOSITORY_PERMISSIONS,
    ),
    "reviewer": Role(
        "Reviews the software factory's pull requests and merges the ones that pass.",
        _REPOSITORY_PERMISSIONS,
    ),
}


def item_title(role):
    return f"github-app-{role}"


def check_name(name):
    if not NAME_RE.fullmatch(name):
        raise FleetError("App name: 1 to 34 lower-case letters, digits and hyphens, starting with a letter or digit")
    return name


def manifest(role, name, redirect_url):
    """The App as GitHub should create it: private, no webhook, least permissions."""
    return {
        "name": check_name(name),
        "url": f"{GITHUB}/apps/{name}",
        "description": ROLES[role].description,
        # GitHub requires a webhook URL even for an App that receives no events.
        "hook_attributes": {"url": "https://example.com/", "active": False},
        "redirect_url": redirect_url,
        "public": False,
        "default_permissions": dict(ROLES[role].permissions),
        "default_events": [],
    }


def exchange_code(code):
    """Trade GitHub's one-time code for the App's id and private key."""
    if not CODE_RE.fullmatch(code):
        raise FleetError("GitHub returned a code in an unexpected form")
    request = urllib.request.Request(
        f"{API}/app-manifests/{code}/conversions", method="POST",
        headers={"Accept": "application/vnd.github+json", "User-Agent": "fleet"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as error:
        raise FleetError(f"GitHub refused the registration code (HTTP {error.code})") from error
    except (urllib.error.URLError, TimeoutError, ValueError) as error:
        raise FleetError("could not reach GitHub to finish the registration") from error


def check_registration(result):
    """Keep only what the factory needs, and fail early on an unexpected answer."""
    try:
        app = {
            "app_id": int(result["id"]),
            "slug": str(result["slug"]),
            "name": str(result["name"]),
            "client_id": str(result["client_id"]),
            "pem": str(result["pem"]),
        }
    except (KeyError, TypeError, ValueError) as error:
        raise FleetError("GitHub's registration answer is missing the App id, slug or private key") from error
    if "PRIVATE KEY" not in app["pem"]:
        raise FleetError("GitHub's registration answer does not contain a private key")
    return app


def start_page(name, state, document):
    action = f"{GITHUB}/settings/apps/new?state={urllib.parse.quote(state, safe='')}"
    return (
        '<!doctype html><meta charset="utf-8">'
        f"<title>Register {html.escape(name)}</title>"
        f'<form id="register" method="post" action="{html.escape(action, quote=True)}">'
        f'<input type="hidden" name="manifest" value="{html.escape(json.dumps(document), quote=True)}">'
        f"<p>Registering the GitHub App <b>{html.escape(name)}</b>.</p>"
        "<p><button>Continue to GitHub</button></p></form>"
        '<script>document.getElementById("register").submit()</script>'
    )


class Registration:
    """One App registration: a loopback server that lives until GitHub calls back."""

    def __init__(self, role, name, *, exchange=exchange_code):
        if role not in ROLES:
            raise FleetError(f"unknown role {role!r}; expected one of {', '.join(ROLES)}")
        self.name = check_name(name)
        self.exchange = exchange
        self.state = secrets.token_urlsafe(32)
        self.result = None
        self.error = None
        self.server = HTTPServer(("127.0.0.1", 0), self._handler())
        self.server.timeout = 0.5
        self.host = f"127.0.0.1:{self.server.server_port}"
        self.url = f"http://{self.host}/"
        self.manifest = manifest(role, self.name, f"{self.url}callback")

    def _handler(registration):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *arguments):
                """Stay quiet: the request line carries the one-time code."""

            def reply(self, status, text):
                body = text.encode()
                self.send_response(status)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                # A page on another site must not be able to drive this server
                # by pointing a name at the loopback address.
                if self.headers.get("Host") != registration.host:
                    return self.reply(400, "Unexpected host.")
                target = urllib.parse.urlsplit(self.path)
                if target.path == "/":
                    return self.reply(200, start_page(registration.name, registration.state, registration.manifest))
                if target.path == "/callback":
                    return self.reply(*registration.receive(urllib.parse.parse_qs(target.query)))
                return self.reply(404, "Not found.")

        return Handler

    def receive(self, query):
        """Handle GitHub's redirect. Returns the (status, page) to show."""
        if self.result or self.error:
            return 409, "This registration has already finished. Return to the terminal."
        state = query.get("state", [""])[0]
        code = query.get("code", [""])[0]
        if not hmac.compare_digest(state.encode(), self.state.encode()):
            return 400, "This link does not belong to the registration in progress."
        if not code:
            return 400, "GitHub did not send a registration code."
        try:
            self.result = check_registration(self.exchange(code))
        except FleetError as error:
            self.error = error
            return 502, f"Registration failed: {html.escape(str(error))}. Return to the terminal."
        return 200, f"Registered <b>{html.escape(self.result['slug'])}</b>. Return to the terminal."

    def wait(self, timeout=REGISTRATION_TIMEOUT):
        """Serve until GitHub calls back. Returns the App, without discarding its key."""
        deadline = time.monotonic() + timeout
        try:
            while not (self.result or self.error):
                if time.monotonic() > deadline:
                    raise FleetError(f"no confirmation from GitHub within {timeout}s; nothing was registered here")
                self.server.handle_request()
        finally:
            self.server.server_close()
        if self.error:
            raise self.error
        return self.result


def fallback_path(role):
    return root_dir() / "private" / "github-apps" / f"{item_title(role)}.pem"


def store(app, role, vault):
    """Put the App's key and identifiers in 1Password. Never lose the key."""
    try:
        onepassword.create_credential_item(
            vault, item_title(role), credential=app["pem"],
            fields={key: app[key] for key in ("app_id", "client_id", "slug", "name")},
            notes=f"{ROLES[role].description} The credential is the App's private key. "
                  "The factory signs with it to mint short-lived repository tokens.",
        )
    except FleetError as error:
        path = fallback_path(role)
        write_secret(path, app["pem"])
        raise FleetError(
            f"{error}. GitHub issues this key once, so it was saved to {path} (mode 0600). "
            f"App id {app['app_id']}, slug {app['slug']}. Move it into 1Password and delete the file."
        ) from error


def install_url(slug):
    return f"{GITHUB}/apps/{slug}/installations/new"


def ensure_unregistered(role, vault):
    """Fail before anyone clicks in GitHub, and surface the 1Password prompt early."""
    if item_title(role) in onepassword.item_titles(vault):
        raise FleetError(
            f"{item_title(role)} already exists in the {vault} vault; the {role} App is registered. "
            "To start over, delete the App on GitHub and that item, then run this again."
        )
