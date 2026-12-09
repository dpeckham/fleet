{ config, lib, pkgs, guestSystem, ... }:
let
  cfg = config.fleet;
  sshPolicy = builtins.fromJSON (builtins.readFile ../services/ssh/policy.json);
  signatureAlgorithms = map (signature: signature.algorithm) sshPolicy.signatures;
  # sshd takes these as one comma-separated value, most preferred first.
  signatureList = lib.concatStringsSep "," signatureAlgorithms;
  update = pkgs.writeShellApplication {
    name = "fleet-orca-update";
    runtimeInputs = [ pkgs.coreutils config.virtualisation.incus.clientPackage pkgs.nix pkgs.util-linux ];
    text = ''
      [ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }
      [ "''${1:-}" = --apply ] || {
        echo "Back up the Orca guest first. Use --apply to switch the existing guest OS and Orca server." >&2
        exit 1
      }
      exec 9>/run/lock/fleet-orca.lock
      flock -n 9
      export INCUS_PROJECT=fleet-services
      [ "$(incus config get orca user.fleet.owner)" = fleet ] || {
        echo "Refusing to update an unmanaged instance." >&2; exit 1;
      }
      # Transfer the closure without enabling guest SSH or granting it host access.
      closure=$(nix-store --query --requisites ${guestSystem})
      readarray -t paths <<< "$closure"
      nix-store --export "''${paths[@]}" |
        incus exec orca -- nix-store --import >/dev/null
      incus exec orca -- nix-env --profile /nix/var/nix/profiles/system --set ${guestSystem}
      incus exec orca -- ${guestSystem}/bin/switch-to-configuration switch
      # NixOS does not restart services in a user's session; the guest's helper
      # restarts the Orca server if its definition changed and installs any newly
      # declared agents. Open terminals stay with Orca's terminal daemon.
      incus exec orca -- fleet-orca reconcile
      incus exec orca -- fleet-orca check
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
            (key: lib.any (algorithm: lib.hasPrefix "${algorithm} " key) signatureAlgorithms
              && !(lib.hasInfix "example-only" key)) cfg.adminKeys
        );
        message = "Supply real administrator public keys of type ${lib.concatStringsSep " or " signatureAlgorithms}; ed25519-sk, RSA and ECDSA keys are not accepted.";
      }
      {
        assertion = lib.versionAtLeast config.services.openssh.package.version sshPolicy.hostMinimumVersion;
        message = "The host SSH policy requires OpenSSH ${sshPolicy.hostMinimumVersion} or newer.";
      }
      {
        assertion = config.services.openssh.enable
          && config.services.openssh.settings.AuthenticationMethods == "publickey"
          && !config.services.openssh.settings.PasswordAuthentication
          && !config.services.openssh.settings.KbdInteractiveAuthentication
          && config.services.openssh.settings.PermitRootLogin == "no"
          && config.services.openssh.settings.PubkeyAcceptedAlgorithms == signatureList
          && config.services.openssh.settings.HostKeyAlgorithms == signatureList
          && config.services.openssh.settings.KexAlgorithms == sshPolicy.kexAlgorithms;
        message = "Host SSH must remain key-only and non-root, with policy signatures and no classical key exchange.";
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
      # One host key per policy signature algorithm, so a client limited to
      # either algorithm can still verify this host's identity.
      hostKeys = map (signature: {
        type = signature.keyType;
        path = "/etc/ssh/ssh_host_${lib.replaceStrings [ "-" ] [ "_" ] signature.keyType}_key";
      }) sshPolicy.signatures;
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
        PubkeyAcceptedAlgorithms = signatureList;
        HostKeyAlgorithms = signatureList;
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
