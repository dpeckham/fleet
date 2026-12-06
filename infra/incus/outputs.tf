output "rakazo_instance" {
  value = "${incus_project.services.name}/${incus_instance.rakazo.name}"
}

output "rakazo_private_address" {
  description = "Private management detail: do not paste into public issues."
  value       = incus_instance.rakazo.ipv4_address
  sensitive   = true
}
