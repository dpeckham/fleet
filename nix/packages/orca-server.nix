# The Orca server (`orca serve`), repackaged from the upstream release tarball.
# The release is pinned by version and content hash in services/orca/upstream.json.
#
# Orca fingerprints its own program files at startup and refuses to run when they
# differ from the release, so nothing here is patched, stripped or rewritten. Its
# bundled Node and native helpers therefore need the conventional Linux loader at
# run time, which a NixOS system provides with programs.nix-ld.
{ lib, stdenvNoCC, fetchurl }:
let
  pin = builtins.fromJSON (builtins.readFile ../../services/orca/upstream.json);
in
stdenvNoCC.mkDerivation {
  pname = "orca-server";
  inherit (pin) version;
  src = fetchurl {
    url = "https://github.com/stablyai/orca/releases/download/v${pin.version}/orca-server-linux-x64.tar.gz";
    inherit (pin) hash;
  };

  dontConfigure = true;
  dontBuild = true;
  dontFixup = true;

  installPhase = ''
    runHook preInstall
    mkdir -p "$out/lib" "$out/bin"
    cp -R . "$out/lib/orca-server"
    ln -s ../lib/orca-server/bin/orca-ide "$out/bin/orca-ide"
    runHook postInstall
  '';

  # The pinned hash must belong to the pinned version.
  doInstallCheck = true;
  installCheckPhase = ''
    runHook preInstallCheck
    grep -Fx "orca ${pin.version}" "$out/lib/orca-server/VERSION"
    runHook postInstallCheck
  '';

  meta = {
    description = "Orca runtime server without the desktop application";
    homepage = "https://github.com/stablyai/orca";
    license = lib.licenses.mit;
    sourceProvenance = [ lib.sourceTypes.binaryNativeCode ];
    platforms = [ "x86_64-linux" ];
    mainProgram = "orca-ide";
  };
}
