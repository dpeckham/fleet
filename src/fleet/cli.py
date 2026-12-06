"""Operator CLI for private inventory, read-only fleet status, and Lima VM lifecycle."""

import json
import os
from pathlib import Path

import click
from click.shell_completion import CompletionItem, get_completion_class

from . import runner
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
    """Manage infrastructure, not application repositories or agent processes."""


@cli.group(context_settings=CONTEXT, epilog=examples("fleet host add mac --backend lima", "fleet host list"))
def host():
    """Register machines privately. Registration never changes a host."""


@host.command("add", context_settings=CONTEXT,
              epilog=examples("fleet host add mac --backend lima",
                              "fleet host add linux --backend incus --ssh operator@host.example"))
@click.argument("name")
@click.option("--backend", type=click.Choice(BACKENDS), required=True)
@click.option("--ssh", "target", default="", help="USER@HOST[:PORT]; omit for this computer.")
@click.option("--identity", type=click.Path(exists=True, dir_okay=False), default=None,
              help="Existing local SSH private-key path. Its contents are never copied.")
def host_add(name, backend, target, identity):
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
    Inventory().set_host(Host(name, backend, address, user, port, identity or ""))
    click.echo(f"Registered {name}. No host configuration changed.")


@host.command("list", context_settings=CONTEXT, epilog=examples("fleet host list"))
def host_list():
    """List registered hosts."""
    for entry in Inventory().hosts().values():
        click.echo(f"{entry.name}\t{entry.backend}\t{entry.address}")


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


def main():
    cli()


if __name__ == "__main__":
    main()
