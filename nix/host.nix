{ config, lib, pkgs, rakazoSystem, ... }:
let
  cfg = config.fleet;
  sshPolicy = builtins.fromJSON (builtins.readFile ../services/ssh/policy.json);
  update = pkgs.writeShellApplication {
    name = "fleet-rakazo-update";
    runtimeInputs = [ pkgs.coreutils config.virtualisation.incus.clientPackage pkgs.nix pkgs.util-linux ];
    text = ''
      [ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }
      [ "''${1:-}" = --apply ] || {
        echo "Back up Rakazo first. Use --apply to switch the existing guest OS and application." >&2
        exit 1
      }
      exec 9>/run/lock/fleet-rakazo.lock
      flock -n 9
      export INCUS_PROJECT=fleet-services
      [ "$(incus config get rakazo user.fleet.owner)" = fleet ] || {
        echo "Refusing to update an unmanaged instance." >&2; exit 1;
      }
      # Transfer the closure without enabling guest SSH or granting it host access.
      closure=$(nix-store --query --requisites ${rakazoSystem})
      readarray -t paths <<< "$closure"
      nix-store --export "''${paths[@]}" |
        incus exec rakazo -- nix-store --import >/dev/null
      incus exec rakazo -- nix-env --profile /nix/var/nix/profiles/system --set ${rakazoSystem}
      incus exec rakazo -- ${rakazoSystem}/bin/switch-to-configuration switch
      incus exec rakazo -- systemctl is-active rakazo.service
    '';
  };
in {
  options.fleet = {
    adminUser = lib.mkOption { type = lib.types.str; default = "operator"; };
    adminKeys = lib.mkOption { type = lib.types.listOf lib.types.str; default = []; };
    managementInterfaces = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ "tailscale0" ];
    };
    evaluationOnly = lib.mkOption { type = lib.types.bool; default = false; internal = true; };
  };

  config = {
    assertions = [
      {
        assertion = cfg.evaluationOnly || (
          cfg.adminKeys != [] && lib.all
            (key: lib.hasPrefix "${sshPolicy.publicKeyAlgorithm} " key
              && !(lib.hasInfix "example-only" key)) cfg.adminKeys
        );
        message = "Supply real ssh-mldsa44-ed25519 administrator public keys; ed25519-sk is not post-quantum.";
      }
      {
        assertion = lib.versionAtLeast config.services.openssh.package.version sshPolicy.minimumVersion;
        message = "Strict post-quantum SSH requires OpenSSH 10.6p2 or newer.";
      }
      {
        assertion = config.services.openssh.enable
          && config.services.openssh.settings.AuthenticationMethods == "publickey"
          && !config.services.openssh.settings.PasswordAuthentication
          && !config.services.openssh.settings.KbdInteractiveAuthentication
          && config.services.openssh.settings.PermitRootLogin == "no"
          && config.services.openssh.settings.PubkeyAcceptedAlgorithms == sshPolicy.publicKeyAlgorithm
          && config.services.openssh.settings.HostKeyAlgorithms == sshPolicy.publicKeyAlgorithm
          && config.services.openssh.settings.KexAlgorithms == sshPolicy.kexAlgorithms;
        message = "Host SSH must remain key-only, non-root, and post-quantum without classical fallback.";
      }
    ];
    system.stateVersion = "26.05";
    nix.settings.experimental-features = [ "nix-command" "flakes" ];
    nix.settings.allowed-users = [ "root" cfg.adminUser ];
    nix.settings.trusted-users = [ "root" ];
    nix.optimise.automatic = true;

    boot.loader.systemd-boot.enable = true;
    boot.loader.efi.canTouchEfiVariables = true;
    boot.kernelModules = [ "kvm-amd" ];
    hardware.enableRedistributableFirmware = true;
    hardware.cpu.amd.updateMicrocode = true;
    networking.useDHCP = lib.mkDefault true;
    networking.nftables.enable = true;
    networking.firewall.enable = true;
    networking.firewall.interfaces = (lib.genAttrs cfg.managementInterfaces (_: {
      allowedTCPPorts = [ 22 ];
    })) // {
      # Incus may serve DHCP/DNS, but guests get no host SSH or management API.
      fleetbr0 = {
        allowedUDPPorts = [ 53 67 ];
        allowedTCPPorts = [ 53 ];
      };
    };
    services.openssh = {
      enable = true;
      openFirewall = false;
      authorizedKeysInHomedir = false;
      hostKeys = [{
        type = sshPolicy.keyType;
        path = "/etc/ssh/ssh_host_mldsa44_ed25519_key";
      }];
      settings = {
        AuthenticationMethods = "publickey";
        PubkeyAuthentication = true;
        PermitEmptyPasswords = false;
        PasswordAuthentication = false;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "no";
        AllowUsers = [ cfg.adminUser ];
        AllowAgentForwarding = false;
        X11Forwarding = false;
        PubkeyAcceptedAlgorithms = sshPolicy.publicKeyAlgorithm;
        HostKeyAlgorithms = sshPolicy.publicKeyAlgorithm;
        KexAlgorithms = sshPolicy.kexAlgorithms;
      };
    };
    services.tailscale.enable = true;
    services.tailscale.openFirewall = true;
    security.sudo.wheelNeedsPassword = false;
    users.users.${cfg.adminUser} = {
      isNormalUser = true;
      extraGroups = [ "wheel" ];
      openssh.authorizedKeys.keys = cfg.adminKeys;
    };
    # No application user joins incus-admin. The API is Unix-socket-only.
    virtualisation.incus = {
      enable = true;
      package = pkgs.incus;
      # OpenTofu exclusively owns networks, pools, projects, images and instances.
    };
    environment.systemPackages = [ update pkgs.git pkgs.jq pkgs.opentofu ];
  };
}
