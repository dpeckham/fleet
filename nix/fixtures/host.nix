# Evaluation fixture only. Bootstrap generates real settings privately.
{ ... }:
{
  networking.hostName = "fleet-host";
  time.timeZone = "UTC";
  fleet = {
    adminUser = "operator";
    adminKeys = [ "ssh-mldsa44-ed25519 AAAA example-only" ];
    managementInterfaces = [ "tailscale0" ];
  };
}
