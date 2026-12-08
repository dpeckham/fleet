mock_provider "incus" {}

variables {
  image_directory = "/example/image"
  bridge_address  = "10.73.0.1/24"
}

run "isolated_vm" {
  command = plan
  assert {
    condition     = incus_instance.orca.type == "virtual-machine"
    error_message = "Orca runs unsandboxed agents: it must be a VM, not a shared-kernel container."
  }
  assert {
    condition     = incus_instance.orca.config["boot.autostart"] == "true"
    error_message = "Orca must restart after a host reboot."
  }
  assert {
    condition     = incus_network.services.config["ipv6.address"] == "none"
    error_message = "Do not introduce an unmanaged IPv6 path."
  }
  assert {
    condition     = length(incus_profile.orca.device) == 2
    error_message = "Only the guest root disk and network may be attached."
  }
}

run "reject_public_bridge" {
  command = plan
  variables {
    bridge_address = "203.0.113.1/24"
  }
  expect_failures = [var.bridge_address]
}
