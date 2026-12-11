# lockgraph, pinned at its v0.10.0 release: the converter pnpm-to-yarn.nix
# runs to write a yarn 1 lock from a pnpm one. The release does not ship its
# build (dist/ is not in the tag), so the package is built from the tag's source
# and package-lock.json with the repository's own build:dist script, and
# package.json's exports point at the result: dist/index.js, which
# lib/node/lockgraph-convert.mjs imports.
{ pkgs }:
pkgs.buildNpmPackage {
  pname = "lockgraph";
  version = "0.10.0";
  src = pkgs.fetchFromGitHub {
    owner = "lockgraph";
    repo = "lockgraph";
    rev = "v0.10.0";
    hash = "sha256-CGkgFxDeeiJ9tMVdgavZ5ijFZPNC03psBJVI6LflfdA=";
  };
  npmDepsHash = "sha256-WLPNQDqpwTRS2bp1jt7hG2jhReYVWHiqpx5gDRpPSAU=";
  # Install scripts off: bun's (a devDependency the build never runs) fetches a
  # platform binary the sandbox does not have, and nothing else needs one.
  npmFlags = [ "--ignore-scripts" ];
  npmBuildScript = "build:dist";
}
