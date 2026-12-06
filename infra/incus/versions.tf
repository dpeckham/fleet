terraform {
  required_version = ">= 1.11.0, < 2.0.0"
  required_providers {
    incus = {
      source  = "lxc/incus"
      version = "1.2.1"
    }
  }
  # Set path explicitly at init time, outside the checkout. Never store state in Git.
  backend "local" {}
}

# Run on the host as root. No exposed Incus API, remote token or copied client key.
provider "incus" {
  default_remote = "local"
  remote {
    name    = "local"
    address = "unix://"
  }
}
