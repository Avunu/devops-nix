# lib.playwright without a browser: the kit's units under node
# (tests/test_playwright_kit.mjs), and the version check refusing a suite that
# locks another Playwright than nixpkgs'. The VM is lib-playwright-run.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  mismatch = builtins.tryEval (
    builtins.seq
      (self.lib.playwright.mkSuite {
        inherit pkgs;
        label = "nix-devops";
        name = "mismatch";
        workspace = ../tests/fixtures/playwright/mismatch;
      }).drvPath
      true
  );
  relaxed = self.lib.playwright.mkSuite {
    inherit pkgs;
    label = "nix-devops";
    name = "relaxed";
    workspace = ../tests/fixtures/playwright/mismatch;
    strictVersion = false;
  };
in
assert lib.assertMsg (!mismatch.success) "lib.playwright: a lock of another minor was not refused";
assert lib.assertMsg (
  self.lib.playwright.lockedVersion ../tests/fixtures/playwright/mismatch == "1.0.0"
) "lib.playwright: the locked version was not read";
checks.script "lib-playwright"
  {
    tools = [ pkgs.nodejs ];
    env.KIT = "${self.lib.playwright.kit}";
  }
  ''
    node --test ${../tests/test_playwright_kit.mjs}
    # strictVersion = false builds, with nixpkgs' Playwright in its tree.
    test -x ${lib.getExe relaxed}
    test "$(readlink ${relaxed.tree}/node_modules/@playwright/test)" = \
      ${relaxed.playwright}/lib/node_modules/@playwright/test
  ''
