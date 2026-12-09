{ config, lib, pkgs, modulesPath, ... }:
let
  orca = pkgs.callPackage ../packages/orca-server.nix { };
  port = 6768;
  serve = pkgs.writeShellScript "orca-serve" ''
    # Cap each terminal at half of this guest's memory, whatever size the VM was
    # given: one runaway build is killed before it takes the server and the OS
    # with it.
    while read -r key value _; do
      if [ "$key" = MemTotal: ]; then total_kb=$value; fi
    done < /proc/meminfo
    export ORCA_TERMINAL_MEMORY_MAX="$(( total_kb / 2 ))K"
    exec ${orca}/bin/orca-ide serve --supervise --no-pairing --port ${toString port} --refuse-public
  '';
  deployKey = pkgs.writeShellApplication {
    name = "fleet-orca-deploy-key";
    runtimeInputs = [ pkgs.coreutils pkgs.gnugrep pkgs.openssh pkgs.git ];
    text = builtins.readFile ../../services/orca/deploy-key.sh;
  };
  # Orca and its CLI live in the orca user's systemd session; guest
  # administration arrives as root through incus exec, with a bare environment.
  manage = pkgs.writeShellApplication {
    name = "fleet-orca";
    runtimeInputs = [ pkgs.coreutils pkgs.gnused pkgs.util-linux pkgs.systemd pkgs.bashInteractive ];
    text = ''
      [ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }
      cd ${config.users.users.orca.home}
      session=(runuser -u orca -- env "HOME=${config.users.users.orca.home}" "XDG_RUNTIME_DIR=/run/user/${toString config.users.users.orca.uid}")
      listening() { (exec 3<>/dev/tcp/127.0.0.1/${toString port}) 2>/dev/null; }
      case "''${1:-}" in
        check)
          # The session starts after the guest agent answers; allow it a minute.
          for _ in $(seq 60); do
            if "''${session[@]}" systemctl --user is-active --quiet orca-serve.service 2>/dev/null && listening; then
              exit 0
            fi
            sleep 1
          done
          echo "The Orca server is not accepting connections." >&2
          exit 1
          ;;
        restart)
          "''${session[@]}" systemctl --user daemon-reload
          "''${session[@]}" systemctl --user restart orca-serve.service
          ;;
        # After a system update. NixOS does not restart services in a user's
        # session, and most updates do not touch the server: restart it only when
        # its definition changed, so clients are not disconnected for nothing.
        reconcile)
          "''${session[@]}" systemctl --user daemon-reload
          pid=$("''${session[@]}" systemctl --user show --property MainPID --value orca-serve.service)
          running=
          if [ "$pid" != 0 ] && [ -r "/proc/$pid/environ" ]; then
            running=$(tr '\0' '\n' < "/proc/$pid/environ" | sed -n 's/^FLEET_ORCA_SERVE=//p')
          fi
          if [ "$running" != "${serve}" ]; then
            "''${session[@]}" systemctl --user restart orca-serve.service
          fi
          "''${session[@]}" systemctl --user restart --no-block orca-agents.service
          ;;
        # Install the declared agents now and show what this user gets.
        agents) exec "''${session[@]}" bash -lc "cd && mise install && mise ls --current" ;;
        # Login shells, so both see the PATH and loader settings the server has.
        cli) shift; exec "''${session[@]}" bash -lc "exec orca-ide \"\$@\"" orca-ide "$@" ;;
        shell) exec "''${session[@]}" bash -l ;;
        # Prints the public key to register on GitHub; the private key stays here.
        deploy-key) shift; exec "''${session[@]}" ${deployKey}/bin/fleet-orca-deploy-key "$@" ;;
        *) echo "Usage: fleet-orca {check|restart|reconcile|agents|shell|deploy-key <owner>/<repository>|cli <orca-ide arguments>}" >&2; exit 1 ;;
      esac
    '';
  };
in {
  imports = [ (modulesPath + "/virtualisation/incus-virtual-machine.nix") ];
  system.stateVersion = "26.05";
  networking.hostName = "orca";
  networking.useDHCP = true;
  networking.firewall.enable = true;
  # Orca listens on every interface; only the tailnet may reach it.
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ port ];
  # Administration goes through incus exec; no SSH endpoint in this guest.
  services.openssh.enable = lib.mkForce false;
  users.users.root.initialHashedPassword = lib.mkForce "!";
  services.getty.helpLine = lib.mkForce "";
  system.installer.channel.enable = false;
  nix.settings.experimental-features = [ "nix-command" "flakes" ];
  services.tailscale.enable = true;
  services.tailscale.openFirewall = true;

  # Orca runs terminals and coding agents with this user's permissions and does
  # not sandbox them. The user has no route to root: no sudo, no wheel.
  users.users.orca = {
    isNormalUser = true;
    uid = 1000;
    # Start the user's systemd session, and with it the server, at boot.
    linger = true;
  };
  security.sudo.enable = false;
  # Agents must never be asked whether to trust a host. This is the Ed25519 host
  # key GitHub publishes at https://api.github.com/meta.
  programs.ssh.knownHosts."github.com".publicKey =
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl";
  # Orca's bundled Node and helpers run unmodified (see the package), and so do
  # the tools agents download: both need the conventional Linux loader.
  programs.nix-ld.enable = true;
  environment.localBinInPath = true;
  zramSwap.enable = true;
  environment.systemPackages = [ orca manage pkgs.git pkgs.mise ];
  # mise supplies each project's toolchain. Its shims go on the login PATH, which
  # the Orca server and the commands agents run inherit; a shell someone types
  # into gets full activation.
  environment.loginShellInit = ''
    eval "$(${pkgs.mise}/bin/mise activate bash --shims)"
  '';
  programs.bash.interactiveShellInit = ''
    eval "$(${pkgs.mise}/bin/mise activate bash)"
  '';
  # On NixOS mise compiles Node and Python from source unless told otherwise,
  # because prebuilt binaries normally cannot run. Here nix-ld runs them.
  environment.variables.MISE_ALL_COMPILE = "false";
  # The coding agents this guest provides, as mise's system configuration.
  environment.etc."mise/config.toml".source = ../../services/orca/agents.toml;

  # Orca's own `serve service install` unit, declared instead of generated.
  systemd.user.services.orca-serve = {
    description = "Orca server (orca serve --supervise)";
    wantedBy = [ "default.target" ];
    unitConfig = {
      ConditionUser = "orca";
      StartLimitIntervalSec = 900;
      StartLimitBurst = 5;
    };
    environment = {
      ORCA_TELEMETRY_DISABLED = "1";
      # Identifies this definition to `fleet-orca reconcile`.
      FLEET_ORCA_SERVE = "${serve}";
    };
    serviceConfig = {
      # A login shell, so terminals and agents see the same PATH the user does.
      ExecStart = "${pkgs.runtimeShell} -lc 'exec ${serve}'";
      Restart = "on-failure";
      RestartSec = 10;
      TimeoutStopSec = 90;
      # Terminals belong to Orca's terminal daemon and outlive a server restart.
      KillMode = "process";
      TasksMax = "infinity";
    };
  };

  # Installs what services/orca/agents.toml declares, for the orca user, when the
  # session starts and after each system update.
  systemd.user.services.orca-agents = {
    description = "Install the coding agents declared for this guest";
    wantedBy = [ "default.target" ];
    unitConfig = {
      ConditionUser = "orca";
      StartLimitIntervalSec = 900;
      StartLimitBurst = 10;
    };
    serviceConfig = {
      Type = "oneshot";
      ExecStart = "${pkgs.runtimeShell} -lc 'cd && exec mise install'";
      # The network may not be up yet when the session starts.
      Restart = "on-failure";
      RestartSec = 30;
      TimeoutStartSec = "20min";
    };
  };
}
