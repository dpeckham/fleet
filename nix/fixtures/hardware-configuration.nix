# Evaluation fixture, NOT an installation template or target.
# Generate your real file with nixos-generate-config and keep it private.
{ modulesPath, ... }:
{
  imports = [ (modulesPath + "/installer/scan/not-detected.nix") ];
  boot.initrd.availableKernelModules = [ "nvme" "xhci_pci" "ahci" "usb_storage" "sd_mod" ];
  fileSystems."/" = { device = "/dev/disk/by-label/EXAMPLE_ROOT"; fsType = "ext4"; };
  fileSystems."/boot" = { device = "/dev/disk/by-label/EXAMPLE_EFI"; fsType = "vfat"; };
}
