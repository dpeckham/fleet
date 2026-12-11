"""Operator CLI for private inventory, read-only status, a read-only pre-wipe check, and Lima VMs."""

import json
import os
from pathlib import Path

import click
from click.shell_completion import CompletionItem, get_completion_class

from . import runner
from .deprovision import inspect_host, render_report
from .inventory import BACKENDS, FleetError, Host, Inventory, VM, root_dir

CONTEXT = {"help_option_names": ["-h", "--help"]}


def examples(*commands):
    return "\b\nExamples:\n" + "\n".join(f"  {command}" for command in commands)


def complete_names(section):
    def complete(ctx, param, incomplete):
        try:
            entries = getattr(Inventory(), section)()
        except FleetError:
            return []
        return [CompletionItem(name) for name in sorted(entries) if name.startswith(incomplete)]
    return complete


class FleetGroup(click.Group):
    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (FleetError, OSError, ValueError) as error:
            raise click.ClickException(str(error)) from error


@click.group(cls=FleetGroup, context_settings=CONTEXT,
             epilog=examples("fleet host list", "fleet status", "fleet vm create service"))
def cli():
    """Manage infrastructure. Ubuntu provisioning installs one configured factory checkout."""


@cli.group(context_settings=CONTEXT, epilog=examples("fleet host add mac --backend lima", "fleet host list"))
def host():
    """Register machines privately. Registration never changes a host."""


@host.command("add", context_settings=CONTEXT,
              epilog=examples("fleet host add mac --backend lima",
                              "fleet host add linux --backend incus --ssh operator@host.example",
                              "fleet host add server --backend incus --os ubuntu --ssh operator@host.example"))
@click.argument("name")
@click.option("--backend", type=click.Choice(BACKENDS), required=True)
@click.option("--os", "host_os", type=click.Choice(["nixos", "ubuntu", "macos"]), default=None,
              help="Host OS. Defaults to nixos for incus and macos for lima.")
@click.option("--ssh", "target", default="", help="USER@HOST[:PORT]; omit for this computer.")
@click.option("--identity", type=click.Path(exists=True, dir_okay=False), default=None,
              help="Existing local SSH private-key path. Its contents are never copied.")
def host_add(name, backend, target, identity, host_os):
    """Record connection details; enable SSH/Tailscale separately on macOS."""
    user, address, port = "", "local", 22
    if target:
        user, separator, address = target.rpartition("@")
        if not separator:
            user, address = "", target
        if ":" in address:
            address, port_text = address.rsplit(":", 1)
            if not port_text.isdigit():
                raise FleetError("expected USER@HOST[:PORT]")
            port = int(port_text)
        if separator and not user:
            raise FleetError("expected USER@HOST[:PORT]")
    Inventory().set_host(Host(name, backend, address, user, port, identity or "", os=host_os or ""))
    click.echo(f"Registered {name}. No host configuration changed.")


@host.command("list", context_settings=CONTEXT, epilog=examples("fleet host list"))
def host_list():
    """List registered hosts."""
    for entry in Inventory().hosts().values():
        click.echo(f"{entry.name}\t{entry.backend}\t{entry.address}\t{entry.os}")


@cli.command(context_settings=CONTEXT, epilog=examples("fleet status", "fleet status --json"))
@click.option("--json", "as_json", is_flag=True)
def status(as_json):
    """Read instance status without running anything inside guests."""
    rows = []
    for entry in Inventory().hosts().values():
        try:
            found = runner.instances(entry)
        except (FleetError, ValueError, KeyError) as error:
            click.echo(f"{entry.name}: {error}", err=True)
            found = [("-", "unreachable")]
        for name, state in found:
            rows.append({"host": entry.name, "backend": entry.backend, "instance": name, "state": state})
    for row in rows:
        click.echo(json.dumps(row) if as_json else
                   f"{row['host']}\t{row['backend']}\t{row['instance']}\t{row['state']}")


@cli.group(context_settings=CONTEXT, epilog=examples("fleet vm add service --host mac", "fleet vm create service"))
def vm():
    """Manage Lima infrastructure VMs. Incus resources are managed by OpenTofu."""


@vm.command("add", context_settings=CONTEXT,
            epilog=examples("fleet vm add service --host mac",
                            "fleet vm add service --host mac --autostart login"))
@click.argument("name")
@click.option("--host", "host_name", required=True, shell_complete=complete_names("hosts"))
@click.option("--template", default="infra/lima/service.yaml",
              help="Public repo-relative or absolute private Lima YAML.")
@click.option("--autostart", type=click.Choice(["none", "login", "boot"]), default="none")
def vm_add(name, host_name, template, autostart):
    """Record a VM definition without creating it."""
    Inventory().set_vm(VM(name, host_name, template, autostart))
    click.echo(f"Registered {name}. No VM created.")


@vm.command("create", context_settings=CONTEXT, epilog=examples("fleet vm create service"))
@click.argument("name", shell_complete=complete_names("vms"))
def vm_create(name):
    """Create/start a VM, with no host mounts or implicit application bootstrap."""
    entry, machine = Inventory().vm(name)
    state = runner.vm_state(entry, machine)
    if state == "Absent":
        template = Path(machine.template).expanduser()
        if not template.is_absolute():
            template = root_dir() / template
        runner.run(entry, runner.lima_command([
            "--tty=false", "create", f"--name={machine.instance}", "--plain", "--mount-none", "-",
        ]), stdin=template.read_text())
        state = "Stopped"
    if state == "Stopped":
        runner.run(entry, runner.lima_command(["--tty=false", "start", machine.instance]))
    elif state != "Running":
        raise FleetError(f"VM is {state}; resolve it explicitly rather than forcing a restart")
    if machine.autostart != "none":
        arguments = ["--tty=false", "autostart", "enable", f"--condition={machine.autostart}", machine.instance]
        if machine.autostart == "boot":
            user = runner.probe(entry, ["id", "-un"]).strip()
            arguments += ["--user", user]
        runner.run(entry, runner.lima_command(arguments, privileged=machine.autostart == "boot"))


@vm.command("start", context_settings=CONTEXT, epilog=examples("fleet vm start service"))
@click.argument("name", shell_complete=complete_names("vms"))
def vm_start(name):
    """Start an existing VM without changing its definition."""
    entry, machine = Inventory().vm(name)
    state = runner.vm_state(entry, machine)
    if state == "Stopped":
        runner.run(entry, runner.lima_command(["--tty=false", "start", machine.instance]))
    elif state != "Running":
        raise FleetError("VM is not stopped/running; create it first or inspect its state")


@vm.command("stop", context_settings=CONTEXT, epilog=examples("fleet vm stop service"))
@click.argument("name", shell_complete=complete_names("vms"))
def vm_stop(name):
    """Shut down the VM gracefully; keep its disk and configuration."""
    entry, machine = Inventory().vm(name)
    state = runner.vm_state(entry, machine)
    if state == "Running":
        runner.run(entry, runner.lima_command(["--tty=false", "stop", machine.instance]))
    elif state not in ("Absent", "Stopped"):
        raise FleetError(f"VM is {state}; inspect it rather than forcing a stop")


@vm.command("shell", context_settings=CONTEXT,
            epilog=examples("fleet vm shell service", "fleet vm shell service -- uname -a"))
@click.argument("name", shell_complete=complete_names("vms"))
@click.argument("command", nargs=-1, type=click.UNPROCESSED)
def vm_shell(name, command):
    """Open the guest's normal login shell or run a command; no repository assumptions."""
    entry, machine = Inventory().vm(name)
    runner.run(entry, runner.lima_command(["shell", "--workdir", "/", machine.instance, *command]),
               interactive=not command)


@vm.command("destroy", context_settings=CONTEXT, epilog=examples("fleet vm destroy service"))
@click.argument("name", shell_complete=complete_names("vms"))
@click.option("--yes", is_flag=True, help="Explicitly authorize deleting this VM and its data.")
def vm_destroy(name, yes):
    """Delete the VM and all of its data. Its private inventory definition remains."""
    entry, machine = Inventory().vm(name)
    if not yes:
        click.confirm(f"Delete {machine.instance} on {entry.name}, including all guest data?", abort=True)
    if runner.vm_state(entry, machine) != "Absent":
        runner.run(entry, runner.lima_command(["--tty=false", "delete", "--force", machine.instance]))


@cli.command(context_settings=CONTEXT, epilog=examples("fleet completion bash", "fleet completion zsh"))
@click.argument("shell", type=click.Choice(["bash", "zsh"]))
def completion(shell):
    """Print shell completion setup."""
    completer = get_completion_class(shell)(cli, {}, "fleet", "_FLEET_COMPLETE")
    click.echo(completer.source())


@cli.command("deprovision", context_settings=CONTEXT, epilog=examples(
    "fleet deprovision server",
    "fleet deprovision server --json",
    "fleet deprovision server --root ~/src/extra --no-incus",
))
@click.argument("name", metavar="HOST", shell_complete=complete_names("hosts"))
@click.option("--json", "as_json", is_flag=True, help="Print one JSON document.")
@click.option("--root", "roots", multiple=True, metavar="PATH",
              help="Extra host directory to scan. Repeat to add more.")
@click.option("--no-incus", is_flag=True, help="Do not scan Incus instances.")
@click.option("--incus", "force_incus", is_flag=True,
              help="Require an Incus scan. Not clean when Incus cannot be listed.")
@click.option("--depth", type=click.IntRange(1, 20), default=5, show_default=True,
              help="Directory levels to walk below each search root.")
def deprovision(name, as_json, roots, no_incus, force_incus, depth):
    """Report uncommitted work before a host is wiped. Read-only.

    Uses the inventory SSH settings, including strict host-key checking.
    Prints "Clean to proceed." and exits 0 only when nothing needs attention.
    Does not fetch, commit, reset, stash, or delete.
    """
    if no_incus and force_incus:
        raise FleetError("pass only one of --incus and --no-incus")
    report = inspect_host(
        Inventory().host(name), roots,
        incus_mode="off" if no_incus else "on" if force_incus else "auto",
        depth=depth,
    )
    click.echo(json.dumps(report, indent=2) if as_json else render_report(report), nl=as_json)
    if not report["clean"]:
        raise SystemExit(1)


@cli.group(context_settings=CONTEXT, epilog=examples(
    "fleet ubuntu autoinstall --settings private/ubuntu/host.toml",
    "fleet ubuntu provision --settings private/ubuntu/host.toml --dry-run",
))
def ubuntu():
    """Build Ubuntu autoinstall media and provision an installed Ubuntu host."""


@ubuntu.command("factory-config", context_settings=CONTEXT, epilog=examples(
    "fleet ubuntu factory-config --settings private/ubuntu/host.toml",
))
@click.option("--settings", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Mode-0600 private install settings. Never commit this file.")
def ubuntu_factory_config(settings):
    """Print the /etc/factory/factory.toml these settings would write. Writes nothing."""
    from .ubuntu import load_settings, provision_module

    loaded = load_settings(settings, tailscale_key_required=False)
    config = loaded.get("factory_config")
    if config is None:
        raise FleetError(
            "settings have no factory_projects/factory_apps; an existing /etc/factory/factory.toml "
            "would be left alone"
        )
    click.echo(provision_module().render_factory_config(config), nl=False)


@ubuntu.command("autoinstall", context_settings=CONTEXT, epilog=examples(
    "fleet ubuntu autoinstall --settings private/ubuntu/host.toml",
    "fleet ubuntu autoinstall --settings private/ubuntu/host.toml --media",
))
@click.option("--settings", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Mode-0600 private install settings. Never commit this file.")
@click.option("--output", type=click.Path(file_okay=False), default=None,
              help="Destination directory. Default: beside the settings file.")
@click.option("--media", is_flag=True, help="Also build a CIDATA seed ISO. Requires xorriso.")
def ubuntu_autoinstall(settings, output, media):
    """Write autoinstall files from private settings. Does not boot or partition anything."""
    from .ubuntu import default_autoinstall_output, load_release, load_settings, write_autoinstall

    loaded = load_settings(settings)
    destination = Path(output) if output else default_autoinstall_output(settings, loaded)
    write_autoinstall(loaded, load_release(), destination, media=media, settings_path=Path(settings))
    click.echo(f"Wrote autoinstall files to {destination}.")
    click.echo("user-data contains the Tailscale auth key. Delete the directory after the install.")


@ubuntu.command("provision", context_settings=CONTEXT, epilog=examples(
    "fleet ubuntu provision --settings private/ubuntu/host.toml --dry-run",
    "fleet ubuntu provision --settings private/ubuntu/host.toml --host server",
    "fleet ubuntu provision --settings private/ubuntu/host.toml --bundle private/ubuntu/bundle",
))
@click.option("--settings", required=True, type=click.Path(exists=True, dir_okay=False),
              help="Mode-0600 private install settings. Never commit this file.")
@click.option("--host", "host_name", default=None, shell_complete=complete_names("hosts"),
              help="Registered Ubuntu host to provision over SSH.")
@click.option("--bundle", type=click.Path(file_okay=False), default=None,
              help="Write a root-runnable bundle instead of contacting a host.")
@click.option("--dry-run", is_flag=True, help="Validate settings and print the plan. Do not contact a host.")
def ubuntu_provision(settings, host_name, bundle, dry_run):
    """Install Incus, KVM, Docker Sandboxes, Tailscale, SSH policy, and the factory."""
    from .ubuntu import load_settings, plan_text, provision_remote, write_bundle

    if dry_run and (host_name or bundle):
        raise FleetError("pass only --dry-run, or one of --host and --bundle")
    if bool(host_name) == bool(bundle) and not dry_run:
        raise FleetError("pass --host to provision over SSH, or --bundle to write files for the console")
    # The auth key joins a new host to the tailnet. A host that is already on it does not need the key.
    loaded = load_settings(settings, tailscale_key_required=False)
    if dry_run:
        click.echo(plan_text(), nl=False)
        click.echo("No host was contacted.")
        return
    if bundle:
        write_bundle(Path(bundle), loaded)
        click.echo(f"Wrote {bundle}. Copy it to the host and, as root, run:")
        click.echo(f"  python3 {bundle}/ubuntu_provision.py --settings {bundle}/settings.json")
        return
    host = Inventory().host(host_name)
    if host.os != "ubuntu":
        raise FleetError(f"{host_name} is a {host.os} host; this command provisions os = ubuntu only")
    provision_remote(host, loaded)
    click.echo(f"Provisioned {host_name}.")


@cli.group("github-app", context_settings=CONTEXT, epilog=examples(
    "fleet github-app create coder --name example-factory-coder",
    "fleet github-app create reviewer --name example-factory-reviewer",
))
def github_app_group():
    """Register the factory's GitHub Apps. Their keys go to 1Password, not to disk."""


@github_app_group.command("create", context_settings=CONTEXT, epilog=examples(
    "fleet github-app create coder --name example-factory-coder",
    "fleet github-app create reviewer --name example-factory-reviewer --no-browser",
))
@click.argument("role", type=click.Choice(["coder", "reviewer"]))
@click.option("--name", required=True,
              help="App name. GitHub requires it to be unique across all of GitHub.")
@click.option("--vault", default="Factory", show_default=True,
              help="1Password vault that receives the App's private key.")
@click.option("--no-browser", is_flag=True, help="Print the link and do not open a browser.")
def github_app_create(role, name, vault, no_browser):
    """Register one App. You confirm it on GitHub; fleet stores its key in 1Password.

    The App is private, receives no webhooks, and may read and write code,
    pull requests and issues in the repositories you install it on. Its
    private key is not printed.
    """
    from . import github_app

    github_app.check_name(name)
    github_app.ensure_unregistered(role, vault)
    registration = github_app.Registration(role, name)
    click.echo(f"Open {registration.url} and confirm the App on GitHub.")
    if not no_browser:
        click.launch(registration.url)
    app = registration.wait()
    github_app.store(app, role, vault)
    click.echo(f"Registered {app['slug']} (App id {app['app_id']}). "
               f"Its key is in the {vault} vault as {github_app.item_title(role)}.")
    click.echo(f"Install it on the repositories the factory works on: {github_app.install_url(app['slug'])}")


def main():
    cli()


if __name__ == "__main__":
    main()
