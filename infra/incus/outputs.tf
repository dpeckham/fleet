output "orca_instance" {
  value = "${incus_project.services.name}/${incus_instance.orca.name}"
}

output "orca_private_address" {
  description = "Private management detail: do not paste into public issues."
  value       = incus_instance.orca.ipv4_address
  sensitive   = true
}
