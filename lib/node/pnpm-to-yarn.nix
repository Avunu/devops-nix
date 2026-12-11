# lib.node.pnpmToYarn { pkgs }: the pnpm-to-yarn command, which writes a
# folder's yarn.lock from its pnpm-lock.yaml and checks that it still is that
# conversion (python/pnpm_to_yarn.py; docs/conventions.md, JavaScript). Its
# tools are nixpkgs' and the pinned lockgraph's: node runs the converter, and
# yarn 1 runs --verify-install.
{
  pkgs,
  lib,
}:
let
  lockgraph = import ./lockgraph.nix { inherit pkgs; };
in
pkgs.writeShellApplication {
  name = "pnpm-to-yarn";
  text = ''
    PNPM_TO_YARN_NODE=${lib.getExe pkgs.nodejs}
    PNPM_TO_YARN_HELPER=${./lockgraph-convert.mjs}
    PNPM_TO_YARN_LOCKGRAPH=${lockgraph}/lib/node_modules/lockgraph/dist/index.js
    PNPM_TO_YARN_YARN=${lib.getExe pkgs.yarn}
    export PNPM_TO_YARN_NODE PNPM_TO_YARN_HELPER PNPM_TO_YARN_LOCKGRAPH PNPM_TO_YARN_YARN
    exec ${lib.getExe pkgs.python3} ${../../python/pnpm_to_yarn.py} "$@"
  '';
}
