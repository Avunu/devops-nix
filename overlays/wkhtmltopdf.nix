# nixpkgs' wkhtmltopdf is gone from this flake's package set: `pkgs.wkhtmltopdf`
# is pdfkiln (packages/pdfkiln.nix), which ships the same `wkhtmltopdf` and
# `wkhtmltoimage` commands and renders with Chromium. Anything that names
# wkhtmltopdf, from a module's `package` default to a dependent package's
# `buildInputs` (`pkgs.wkhtmltopdf`, `lib.getExe pkgs.wkhtmltopdf`), builds
# against pdfkiln, with no change of its own. `pdfkiln` is added under its own
# name too.
final: _prev:
let
  pdfkiln = final.callPackage ../packages/pdfkiln.nix { };
in
{
  inherit pdfkiln;
  wkhtmltopdf = pdfkiln;
}
