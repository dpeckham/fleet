"""GitHub App registration. No request reaches GitHub and no 1Password vault is touched."""

import json
import stat
import threading
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from fleet import github_app, onepassword
from fleet.cli import cli, github_app_create
from fleet.inventory import FleetError

PEM = "-----BEGIN RSA PRIVATE KEY-----\nnot-a-real-key\n-----END RSA PRIVATE KEY-----\n"
CONVERSION = {
    "id": 4242, "slug": "example-factory-coder", "name": "example-factory-coder",
    "client_id": "Iv1.0123456789abcdef", "pem": PEM,
    "client_secret": "must-not-be-kept", "webhook_secret": "must-not-be-kept",
}
TEMPLATE = {
    "title": "", "category": "API_CREDENTIAL",
    "fields": [
        {"id": "notesPlain", "type": "STRING", "purpose": "NOTES", "label": "notesPlain", "value": ""},
        {"id": "username", "type": "STRING", "label": "username", "value": ""},
        {"id": "credential", "type": "CONCEALED", "label": "credential", "value": ""},
    ],
}


def fetch(url):
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read().decode()
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()


def serve(registration, timeout=10):
    """Run registration.wait() beside the test. Returns a function that collects its outcome."""
    outcome = {}

    def target():
        try:
            outcome["app"] = registration.wait(timeout=timeout)
        except FleetError as error:
            outcome["error"] = error

    thread = threading.Thread(target=target, daemon=True)
    thread.start()

    def finish():
        thread.join(timeout + 5)
        assert not thread.is_alive()
        return outcome

    return finish


@pytest.mark.parametrize("role", sorted(github_app.ROLES))
def test_manifest_is_private_silent_and_least_privilege(role):
    document = github_app.manifest(role, "example-factory-app", "http://127.0.0.1:1/callback")
    assert document["public"] is False
    assert document["hook_attributes"]["active"] is False
    assert document["default_events"] == []
    assert document["redirect_url"] == "http://127.0.0.1:1/callback"
    permissions = document["default_permissions"]
    assert permissions["contents"] == "write" and permissions["pull_requests"] == "write"
    # Neither App may edit CI definitions or administer a repository.
    assert not {"workflows", "administration", "secrets", "members"} & set(permissions)
    assert all(level in ("read", "write") for level in permissions.values())


def test_cli_roles_match_the_module():
    role = next(parameter for parameter in github_app_create.params if parameter.name == "role")
    assert sorted(role.type.choices) == sorted(github_app.ROLES)


@pytest.mark.parametrize("name", ["", "Has-Upper", "-leading", "has space", "a" * 35, "semi;colon"])
def test_rejects_names_github_would_change(name):
    with pytest.raises(FleetError):
        github_app.check_name(name)


def test_start_page_posts_the_manifest_to_github():
    registration = github_app.Registration("coder", "example-factory-coder", exchange=lambda code: CONVERSION)
    finish = serve(registration)
    status, page = fetch(registration.url)
    assert status == 200
    assert f'action="https://github.com/settings/apps/new?state={registration.state}"' in page
    # The manifest travels as an escaped attribute, so quotes in it cannot break out of the page.
    assert "&quot;redirect_url&quot;" in page and '"redirect_url"' not in page
    fetch(f"{registration.url}callback?state={registration.state}&code=abc")
    assert finish()["app"]["slug"] == "example-factory-coder"


def test_callback_requires_the_matching_state_before_any_exchange():
    seen = []

    def exchange(code):
        seen.append(code)
        return CONVERSION

    registration = github_app.Registration("reviewer", "example-factory-reviewer", exchange=exchange)
    finish = serve(registration)
    assert fetch(f"{registration.url}callback?state=wrong&code=abc")[0] == 400
    assert fetch(f"{registration.url}callback?code=abc")[0] == 400
    assert fetch(f"{registration.url}callback?state={registration.state}")[0] == 400
    assert fetch(f"{registration.url}elsewhere")[0] == 404
    assert seen == []
    status, page = fetch(f"{registration.url}callback?state={registration.state}&code=one-time")
    assert status == 200 and "example-factory-coder" in page
    assert seen == ["one-time"]
    app = finish()["app"]
    assert app == {"app_id": 4242, "slug": "example-factory-coder", "name": "example-factory-coder",
                   "client_id": "Iv1.0123456789abcdef", "pem": PEM}
    assert "client_secret" not in app and "webhook_secret" not in app


def test_callback_refuses_a_foreign_host_header():
    registration = github_app.Registration("coder", "example-factory-coder", exchange=lambda code: CONVERSION)
    finish = serve(registration)
    request = urllib.request.Request(
        f"{registration.url}callback?state={registration.state}&code=abc", headers={"Host": "attacker.example"})
    with pytest.raises(urllib.error.HTTPError) as refused:
        urllib.request.urlopen(request, timeout=5)
    assert refused.value.code == 400
    assert registration.result is None
    fetch(f"{registration.url}callback?state={registration.state}&code=abc")
    assert "app" in finish()


def test_failed_exchange_surfaces_and_ends_the_registration():
    def exchange(code):
        raise FleetError("GitHub refused the registration code (HTTP 404)")

    registration = github_app.Registration("coder", "example-factory-coder", exchange=exchange)
    finish = serve(registration)
    assert fetch(f"{registration.url}callback?state={registration.state}&code=abc")[0] == 502
    assert "HTTP 404" in str(finish()["error"])


def test_wait_gives_up_without_a_confirmation():
    registration = github_app.Registration("coder", "example-factory-coder", exchange=lambda code: CONVERSION)
    with pytest.raises(FleetError, match="no confirmation"):
        registration.wait(timeout=0.6)


@pytest.mark.parametrize("answer", [{}, {**CONVERSION, "pem": "not a key"}, {**CONVERSION, "id": "x"}])
def test_rejects_an_incomplete_answer_from_github(answer):
    with pytest.raises(FleetError):
        github_app.check_registration(answer)


def test_exchange_refuses_a_code_that_could_change_the_request_path():
    with pytest.raises(FleetError, match="unexpected form"):
        github_app.exchange_code("../../user")


def fake_op(calls, *, fail_on=None):
    def run(argv, **options):
        calls.append(SimpleNamespace(argv=argv, stdin=options.get("input")))
        if fail_on and fail_on in argv:
            return SimpleNamespace(returncode=1, stdout="", stderr="[ERROR] vault is read-only")
        if argv[1:4] == ["item", "template", "get"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(TEMPLATE), stderr="")
        if argv[1:3] == ["item", "list"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps([{"title": "github-app-coder"}]), stderr="")
        return SimpleNamespace(returncode=0, stdout="{}", stderr="")
    return run


def test_store_sends_the_key_on_stdin_and_never_as_an_argument(monkeypatch):
    calls = []
    monkeypatch.setattr(onepassword.subprocess, "run", fake_op(calls))
    app = github_app.check_registration(CONVERSION)
    github_app.store(app, "coder", "Factory")
    create = calls[-1]
    assert create.argv == ["op", "item", "create", "--vault", "Factory", "--format", "json", "-"]
    assert all("PRIVATE KEY" not in argument for call in calls for argument in call.argv)
    document = json.loads(create.stdin)
    fields = {field["id"]: field for field in document["fields"]}
    assert document["title"] == "github-app-coder"
    assert fields["credential"]["value"] == PEM and fields["credential"]["type"] == "CONCEALED"
    assert fields["app_id"]["value"] == "4242" and fields["slug"]["value"] == "example-factory-coder"
    assert "must-not-be-kept" not in create.stdin


def test_store_keeps_the_key_privately_when_1password_refuses(monkeypatch, tmp_path):
    monkeypatch.setenv("FLEET_ROOT", str(tmp_path))
    monkeypatch.setattr(onepassword.subprocess, "run", fake_op([], fail_on="create"))
    with pytest.raises(FleetError, match="issues this key once") as failure:
        github_app.store(github_app.check_registration(CONVERSION), "reviewer", "Factory")
    saved = tmp_path / "private" / "github-apps" / "github-app-reviewer.pem"
    assert saved.read_text() == PEM
    assert stat.S_IMODE(saved.stat().st_mode) == 0o600
    assert "PRIVATE KEY" not in str(failure.value)


def test_create_stops_before_the_browser_when_the_app_is_already_registered(monkeypatch):
    monkeypatch.setattr(onepassword.subprocess, "run", fake_op([]))
    monkeypatch.setattr(github_app, "Registration", lambda *a, **k: pytest.fail("must not start a registration"))
    result = CliRunner().invoke(cli, ["github-app", "create", "coder", "--name", "example-factory-coder"])
    assert result.exit_code != 0
    assert "already exists" in result.output


def test_missing_op_is_an_operator_error(monkeypatch):
    def missing(*arguments, **options):
        raise FileNotFoundError("op")

    monkeypatch.setattr(onepassword.subprocess, "run", missing)
    with pytest.raises(FleetError, match="not installed"):
        onepassword.item_titles("Factory")
