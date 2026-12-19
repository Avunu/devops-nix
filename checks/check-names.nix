# This repository's own check names, through the same check the products run.
{ pkgs, self }:
self.lib.checks.checkNames {
  inherit pkgs;
  product = "nix-devops";
  checks = self.checks.${pkgs.stdenv.hostPlatform.system};
}
