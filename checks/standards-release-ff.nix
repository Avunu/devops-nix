# The standards-release-ff action's step (tests/standards-release-ff.sh): the
# version-scheme and tag-prefix inputs reach `ci fast-forward` as flags, empty ones
# pass nothing, and bad values are refused before the CLI runs.
{ pkgs, self }:
let
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "devops-nix";
  };
in
checks.script "standards-release-ff"
  {
    tools = [
      pkgs.coreutils
      pkgs.gnugrep
      pkgs.git
    ];
  }
  ''
    bash ${../tests/standards-release-ff.sh} ${../.github/actions/standards-release-ff/release-ff.sh} 2>&1 | tee "$out"
  ''
