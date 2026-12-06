{ lib, pkgs, modulesPath, ... }:
let
  source = builtins.fromJSON (builtins.readFile ../../services/rakazo/upstream.json);
  compose = pkgs.fetchurl {
    url = "https://raw.githubusercontent.com/elie222/rakazo/${source.commit}/infra/compose/docker-compose.images.yml";
    hash = source.composeHash;
  };
  composeFiles = "-f ${compose} -f ${../../services/rakazo/compose.override.yaml}";
  command = "${pkgs.docker-compose}/bin/docker-compose --project-name rakazo --project-directory /var/lib/rakazo --env-file /var/lib/rakazo/secrets.env --env-file /var/lib/rakazo/site.env ${composeFiles}";
  initialise = pkgs.writeScript "rakazo-initialise" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ../../services/rakazo/initialise.py}
  '';
  configure = pkgs.writeScriptBin "fleet-rakazo-configure" ''
    #!${pkgs.python3}/bin/python3
    ${builtins.readFile ../../services/rakazo/configure.py}
  '';
  manage = pkgs.writeShellApplication {
    name = "fleet-rakazo";
    runtimeInputs = [ pkgs.coreutils pkgs.systemd pkgs.docker pkgs.docker-compose pkgs.curl ];
    text = ''
      [ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }
      case "''${1:-}" in
        status) ${command} ps ;;
        check)
          systemctl is-active --quiet rakazo.service
          ${command} ps --all --format json |
            ${pkgs.python3}/bin/python3 ${../../services/rakazo/check_health.py}
          curl --fail --silent --show-error --output /dev/null http://127.0.0.1:5173/
          curl --fail --silent --show-error --output /dev/null http://127.0.0.1:3100/health
          ;;
        first-account) ${command} exec -T api node dist/cli/first-account-link.js ;;
        *) echo "Usage: fleet-rakazo {status|check|first-account}" >&2; exit 1 ;;
      esac
    '';
  };
in {
  imports = [ (modulesPath + "/virtualisation/incus-virtual-machine.nix") ];
  system.stateVersion = "26.05";
  networking.hostName = "rakazo";
  networking.useDHCP = true;
  networking.firewall.enable = true;
  networking.firewall.interfaces.tailscale0.allowedTCPPorts = [ 443 ];
  # Administration goes through incus exec; no SSH endpoint in this guest.
  services.openssh.enable = lib.mkForce false;
  users.users.root.initialHashedPassword = lib.mkForce "!";
  services.getty.helpLine = lib.mkForce "";
  system.installer.channel.enable = false;
  nix.settings.experimental-features = [ "nix-command" "flakes" ];
  services.tailscale.enable = true;
  services.tailscale.openFirewall = true;
  virtualisation.docker.enable = true;
  environment.systemPackages = [ configure manage pkgs.docker-compose pkgs.curl ];
  environment.etc."rakazo/upstream.json".source = ../../services/rakazo/upstream.json;
  systemd.services.rakazo = {
    description = "Pinned Rakazo application stack (no bot computers)";
    wantedBy = [ "multi-user.target" ];
    requires = [ "docker.service" ];
    after = [ "docker.service" "network-online.target" ];
    wants = [ "network-online.target" ];
    path = [ pkgs.docker pkgs.docker-compose ];
    restartTriggers = [ compose ../../services/rakazo/compose.override.yaml initialise ];
    preStart = ''
      ${initialise}
      ${command} config --quiet
    '';
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
      StateDirectory = "rakazo";
      StateDirectoryMode = "0700";
      UMask = "0077";
      ExecStart = "${command} up --detach --wait --wait-timeout 300";
      # Never remove volumes on stop, upgrade, or a host reboot.
      ExecStop = "${command} stop";
      TimeoutStartSec = "20min";
      TimeoutStopSec = "55min";
    };
  };
}
