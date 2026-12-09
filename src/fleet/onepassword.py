"""The 1Password CLI, for secrets that fleet creates and hands to hosts.

Secret values go to `op` on standard input. They are never command-line
arguments, where other processes and shell history could see them, and this
module never returns or logs one.
"""

from __future__ import annotations

import json
import subprocess

from .inventory import FleetError

# Long enough for a person to answer the 1Password approval prompt.
APPROVAL_TIMEOUT = 300
CREDENTIAL_CATEGORY = "API Credential"


def run_op(arguments, *, stdin=None):
    try:
        result = subprocess.run(
            ["op", *arguments], input=stdin, capture_output=True, text=True,
            check=False, timeout=APPROVAL_TIMEOUT,
        )
    except FileNotFoundError as error:
        raise FleetError("the 1Password CLI (op) is not installed; run mise install") from error
    except subprocess.TimeoutExpired as error:
        raise FleetError(
            f"1Password did not answer within {APPROVAL_TIMEOUT}s; was the approval prompt left open?"
        ) from error
    if result.returncode:
        detail = result.stderr.strip()[:500] or f"exit {result.returncode}"
        raise FleetError(f"op {' '.join(arguments[:2])} failed: {detail}")
    return result.stdout


def item_titles(vault):
    """Titles of the items in a vault. Also proves the vault is reachable."""
    return {entry["title"] for entry in json.loads(run_op(["item", "list", "--vault", vault, "--format", "json"]))}


def credential_document(template, title, *, credential, fields, notes):
    """Fill 1Password's own item template: one concealed credential and plain text fields."""
    document = dict(template, title=title)
    filled = []
    for field in template["fields"]:
        field = dict(field)
        if field["id"] == "credential":
            field["value"] = credential
        elif field["id"] == "notesPlain":
            field["value"] = notes
        filled.append(field)
    if not any(field["id"] == "credential" for field in filled):
        raise FleetError("1Password's credential template has no credential field")
    filled += [{"id": name, "type": "STRING", "label": name, "value": str(value)} for name, value in fields.items()]
    document["fields"] = filled
    return document


def create_credential_item(vault, title, *, credential, fields, notes=""):
    """Create an item whose `credential` field holds a secret, with text fields beside it."""
    template = json.loads(run_op(["item", "template", "get", CREDENTIAL_CATEGORY]))
    document = credential_document(template, title, credential=credential, fields=fields, notes=notes)
    run_op(["item", "create", "--vault", vault, "--format", "json", "-"], stdin=json.dumps(document))
