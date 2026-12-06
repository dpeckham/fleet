variable "image_directory" {
  description = "Absolute result path from nix build .#rakazo-image, on this host."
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

variable "rakazo_cpus" {
  type        = number
  description = "vCPU limit, not a claim about the host's physical CPU topology."
  default     = 4
  validation {
    condition     = var.rakazo_cpus >= 1 && floor(var.rakazo_cpus) == var.rakazo_cpus
    error_message = "rakazo_cpus must be a positive integer."
  }
}

variable "rakazo_memory" {
  type        = string
  description = "Initial VM ceiling; leave capacity for the host and a separate coding VM."
  default     = "12GiB"
}

variable "rakazo_disk" {
  type        = string
  description = "Sparse root disk capacity; verify actual host free space before applying."
  default     = "100GiB"
}
