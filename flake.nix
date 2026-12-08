{
  description = "Fleet hosts and isolated application infrastructure";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/64ac961a07ffd23b52f06ae9f6e6fc84dad7906e";

  outputs = { self, nixpkgs }:
    let
      system = "x86_64-linux";
      pkgs = import nixpkgs { inherit system; };
      guest = nixpkgs.lib.nixosSystem {
        inherit system;
        modules = [ ./nix/guests/orca.nix ];
      };
      orcaServer = pkgs.callPackage ./nix/packages/orca-server.nix { };
      image = pkgs.linkFarm "orca-incus-image" [
        {
          name = "metadata.tar.xz";
          path = "${guest.config.system.build.metadata}/${guest.config.image.filePath}";
        }
        {
          name = "rootfs.qcow2";
          path = "${guest.config.system.build.qemuImage}/nixos.qcow2";
        }
      ];
      mkHost = privateDir: nixpkgs.lib.nixosSystem {
        inherit system;
        specialArgs = { guestSystem = guest.config.system.build.toplevel; };
        modules = [
          ./nix/host.nix
          (privateDir + "/hardware-configuration.nix")
          (privateDir + "/host.nix")
        ] ++ nixpkgs.lib.optional
          (privateDir == toString ./nix/fixtures)
          { fleet.evaluationOnly = true; };
      };
      privateDir = builtins.getEnv "FLEET_PRIVATE_DIR";
      bootstrap = pkgs.writeShellApplication {
        name = "fleet-bootstrap";
        runtimeInputs = [
          pkgs.nix pkgs.python3 pkgs.opentofu pkgs.incus.client
          pkgs.tailscale pkgs.iproute2 pkgs.util-linux pkgs.pciutils pkgs.dmidecode
          pkgs.nixos-install-tools pkgs.openssh
        ];
        text = ''
          exec ${pkgs.python3}/bin/python3 ${self.outPath}/scripts/bootstrap.py --source ${self.outPath} "$@"
        '';
      };
    in {
      nixosConfigurations = {
        # No real hardware data is copied into the flake's Git source.
        host =
          assert nixpkgs.lib.assertMsg
            (privateDir != "" && nixpkgs.lib.hasPrefix "/" privateDir)
            "Set FLEET_PRIVATE_DIR to an absolute private directory and use --impure.";
          mkHost privateDir;
        check-host = mkHost (toString ./nix/fixtures);
        orca = guest;
      };

      packages.${system} = {
        orca-image = image;
        orca-server = orcaServer;
        inherit bootstrap;
      };
      apps.${system}.bootstrap = {
        type = "app";
        program = "${bootstrap}/bin/fleet-bootstrap";
      };
      formatter.${system} = pkgs.nixfmt;

      checks.${system} = {
        configuration =
          let host = (mkHost (toString ./nix/fixtures)).config;
          in pkgs.runCommand "fleet-configuration-check" {
            # Force full module evaluation, including NixOS assertions.
            hostSystem = host.system.build.toplevel.drvPath;
            guestSystem = guest.config.system.build.toplevel.drvPath;
            imagePath = image.drvPath;
          } ''
            touch "$out"
          '';
        bootstrap-startup = pkgs.runCommand "fleet-bootstrap-startup-check" { } ''
          ${bootstrap}/bin/fleet-bootstrap --dry-run > "$out"
          grep -q 'not a live installer' "$out"
        '';
        # Builds the pinned release and starts its bundled runtime from the store.
        orca-server = orcaServer;
        orca-helper-runtime =
          let helper = builtins.head (builtins.filter
            (package: (package.name or "") == "fleet-orca")
            guest.config.environment.systemPackages);
          in pkgs.runCommand "fleet-orca-helper-runtime-check" { } ''
            if PATH=/nonexistent ${helper}/bin/fleet-orca invalid > "$out" 2>&1; then
              echo "Invalid helper command unexpectedly succeeded." >&2
              exit 1
            fi
            if grep -Eq 'command not found|No such file or directory' "$out"; then
              cat "$out" >&2
              exit 1
            fi
            grep -Eq 'Run as root|Usage: fleet-orca' "$out"
          '';
      };
    };
}
