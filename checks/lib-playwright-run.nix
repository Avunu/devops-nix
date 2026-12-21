# lib.playwright in a VM: tests/playwright.nix.
{ pkgs, self }:
let
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
in
if pkgs.stdenv.hostPlatform.isLinux then
  checks.nixosTest "lib-playwright-run" (import ../tests/playwright.nix { inherit self pkgs; })
else
  checks.script "lib-playwright-run" { } ''echo "NixOS VM tests are Linux only" > "$out"''
