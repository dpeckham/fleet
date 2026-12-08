resource "incus_storage_pool" "services" {
  name   = "fleet"
  driver = "dir"
  lifecycle {
    prevent_destroy = true
  }
}

resource "incus_network" "services" {
  name = "fleetbr0"
  type = "bridge"
  config = {
    "ipv4.address" = var.bridge_address
    "ipv4.nat"     = "true"
    "ipv6.address" = "none"
  }
}

resource "incus_project" "services" {
  name        = "fleet-services"
  description = "Operator-managed infrastructure; no agent management credentials"
  config = {
    "features.images"   = "true"
    "features.profiles" = "true"
    "features.networks" = "false"
  }
}

resource "incus_profile" "orca" {
  project = incus_project.services.name
  name    = "orca"
  device {
    name = "eth0"
    type = "nic"
    properties = {
      name                      = "eth0"
      network                   = incus_network.services.name
      "security.ipv4_filtering" = "true"
      "security.ipv6_filtering" = "true"
    }
  }
  device {
    name = "root"
    type = "disk"
    properties = {
      path = "/"
      pool = incus_storage_pool.services.name
      size = var.orca_disk
    }
  }
}

resource "incus_image" "orca" {
  project = incus_project.services.name
  source_file = {
    metadata_path = "${var.image_directory}/metadata.tar.xz"
    data_path     = "${var.image_directory}/rootfs.qcow2"
  }
}

resource "incus_instance" "orca" {
  project  = incus_project.services.name
  name     = "orca"
  type     = "virtual-machine"
  image    = incus_image.orca.fingerprint
  profiles = [incus_profile.orca.name]
  running  = true
  config = {
    "user.fleet.owner" = "fleet"
    "boot.autostart"   = "true"
    "limits.cpu"       = tostring(var.orca_cpus)
    "limits.memory"    = var.orca_memory
    # NixOS's generated image is not signed for Secure Boot.
    "security.secureboot" = "false"
  }
  wait_for {
    type = "agent"
  }
  lifecycle {
    prevent_destroy = true
    # New images are for future creates. Update an existing guest in-place with
    # fleet-orca-update; never replace its repositories and sessions to deploy a new image.
    ignore_changes = [image]
  }
}
