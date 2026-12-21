# lib.portLease, run (tests/port-lease.sh): the tool, the ready check, the
# `<product>-ports` command and the holder snippet lib.portLease.mk builds,
# for a stub product, over real sockets on the build sandbox's own loopback.
# The sandbox has a network namespace of its own, so its abstract sockets and
# ports are nobody else's.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  base = 41300;
  options = {
    noun = "instance";
    idField = "stub_id";
    probePath = "/__stub/id";
  };
  lease =
    runtime:
    self.lib.portLease.mk (
      options
      // {
        inherit pkgs runtime;
        product = "stub-nix";
        id = "stub/${lib.removePrefix "snippet-" runtime}";
        name = "stub";
        root = "/stub";
        wants = [
          {
            key = "web";
            port = base + 400;
          }
        ];
        strict = true;
        strictVariable = "STUB_NIX_STRICT_PORTS";
      }
    );
  a = lease "snippet-a";
  b = lease "snippet-b";
  snippet = name: l: pkgs.writeText "stub-nix-hold-${name}" (l.hold { exec = true; });
in
checks.script "lib-port-lease-run"
  {
    tools = [
      pkgs.jq
      pkgs.coreutils
      pkgs.gnugrep
    ];
  }
  ''
    bash ${../tests/port-lease.sh} ${lib.getExe pkgs.python3Minimal} ${toString base} stub-nix \
      ${lib.getExe a.tool} ${lib.getExe a.readyTool} ${lib.getExe a.command} \
      ${snippet "a" a} ${snippet "b" b} 2>&1 | tee "$out"
  ''
