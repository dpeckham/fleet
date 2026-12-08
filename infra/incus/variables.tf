variable "image_directory" {
  description = "Absolute result path from nix build .#orca-image, on this host."
  type        = string
  validation {
    condition     = startswith(var.image_directory, "/")
    error_message = "image_directory must be an absolute local path."
  }
}

variable "bridge_address" {
  description = "Private, non-overlapping IPv4 bridge CIDR. Keep actual topology in private tfvars."
  type        = string
  validation {
    condition = can(cidrhost(var.bridge_address, 1)) && anytrue([
      startswith(var.bridge_address, "10."),
      startswith(var.bridge_address, "192.168."),
      can(regex("^172\\.(1[6-9]|2[0-9]|3[01])\\.", var.bridge_address))
    ])
    error_message = "Choose an RFC1918 IPv4 CIDR that does not overlap the LAN, VPN or Docker."
  }
}

variable "orca_cpus" {
  type        = number
  description = "vCPU limit, not a claim about the host's physical CPU topology."
  default     = 2
  validation {
    condition     = var.orca_cpus >= 1 && floor(var.orca_cpus) == var.orca_cpus
    error_message = "orca_cpus must be a positive integer."
  }
}

variable "orca_memory" {
  type        = string
  description = "VM memory ceiling. Agents and their builds, not the Orca server, set the need."
  default     = "2GiB"
}

variable "orca_disk" {
  type        = string
  description = "Sparse root disk capacity. It can be grown later, not shrunk."
  default     = "20GiB"
}
