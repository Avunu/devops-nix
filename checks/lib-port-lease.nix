# lib.portLease: the holder's command line (strict, relaxable by a variable,
# pinned, hinted, rendering; and the dry run before `devenv up`), the readers,
# the tool's baked-in product, and the refusals at evaluation.
# checks/lib-port-lease-run.nix runs them.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  inherit (self.lib) portLease;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  jq = lib.getExe pkgs.jq;
  common = {
    inherit pkgs;
    product = "stub-nix";
    runtime = "/run/user/1000/devenv-0123abcd";
    id = "stub/devenv-0123abcd";
    name = "stub";
    root = "/home/dev/stub";
    wants = [
      {
        key = "web";
        label = "server";
        port = 8234;
      }
      {
        key = "mail_ui";
        label = "mail-ui";
        host = "localhost";
        port = 8925;
      }
    ];
  };
  full = portLease.mk (
    common
    // {
      noun = "instance";
      idField = "stub_id";
      span = 50;
      strict = true;
      strictVariable = "STUB_NIX_STRICT_PORTS";
      relaxable = false;
      pins = [ "web" ];
      hints = [ "Pick another offset: STUB_NIX_PORT_OFFSET=<n>." ];
      pinHints = [ "The web port is ports.base (8234)." ];
      render = [
        {
          template = "/nix/store/x-server.conf";
          out = "/run/user/1000/devenv-0123abcd/stub-nix/server.conf";
        }
      ];
    }
  );
  plain = portLease.mk common;
  bin = lib.getExe full.tool;
  refused = value: !(builtins.tryEval (builtins.deepSeq value value)).success;
  with' = extra: portLease.mk (common // extra);
in
checks.eval "lib-port-lease" {
  expected = {
    names = {
      tool = "stub-nix-port-lease";
      ready = "stub-nix-lease-ready";
      command = "stub-nix-ports";
    };
    baked = {
      product = "stub-nix";
      noun = "instance";
      idField = "stub_id";
      holder = "stub-nix-ports";
      probePath = null;
    };
    dir = "/run/user/1000/devenv-0123abcd/stub-nix";
    file = "/run/user/1000/devenv-0123abcd/stub-nix/ports.json";
    preferred = {
      web = 8234;
      mail_ui = 8925;
    };
    args = [
      "web/server=127.0.0.1:8234"
      "mail_ui/mail-ui=localhost:8925"
    ];
    read = "$(${jq} -er .mail_ui /run/user/1000/devenv-0123abcd/stub-nix/ports.json)";
    ready = "${lib.getExe full.readyTool} /run/user/1000/devenv-0123abcd";
    hold = lib.concatStringsSep "\n" [
      "_port_lease_strict=--strict"
      "case \"\${STUB_NIX_STRICT_PORTS:-}\" in"
      "  1 | true | yes) _port_lease_strict=--strict ;;"
      "  0 | false | no) : ;;"
      "esac"
      (
        "exec ${bin} hold $_port_lease_strict --runtime /run/user/1000/devenv-0123abcd --id stub/devenv-0123abcd --name stub --root /home/dev/stub --span 50 --pin web"
        + " --hint 'Pick another offset: STUB_NIX_PORT_OFFSET=<n>.' --pin-hint 'The web port is ports.base (8234).'"
        + " --render '/nix/store/x-server.conf=/run/user/1000/devenv-0123abcd/stub-nix/server.conf'"
        + " 'web/server=127.0.0.1:8234' 'mail_ui/mail-ui=localhost:8925'"
      )
    ];
    dryRun = lib.concatStringsSep "\n" [
      "_port_lease_strict="
      (
        "${lib.getExe plain.tool} hold --dry-run $_port_lease_strict --runtime /run/user/1000/devenv-0123abcd --id stub/devenv-0123abcd --name stub --root /home/dev/stub --span 100"
        + " 'web/server=127.0.0.1:8234' 'mail_ui/mail-ui=localhost:8925'"
      )
    ];
    refusals = {
      empty = true;
      badKey = true;
      reservedKey = true;
      idFieldKey = true;
      repeated = true;
      badPort = true;
      labelEquals = true;
      unknownPin = true;
      span = true;
      strictVariable = true;
      product = true;
      idField = true;
      probePath = true;
    };
  };
  actual = {
    names = {
      tool = full.tool.name;
      ready = full.readyTool.name;
      command = full.command.name;
    };
    baked = {
      inherit (full.tool.passthru)
        product
        noun
        idField
        holder
        probePath
        ;
    };
    inherit (full)
      dir
      file
      preferred
      args
      ready
      ;
    read = full.read "mail_ui";
    hold = full.hold { exec = true; };
    dryRun = plain.hold { dryRun = true; };
    refusals = lib.mapAttrs (_: refused) {
      empty = with' { wants = [ ]; };
      badKey = with' {
        wants = [
          {
            key = "Web";
            port = 1;
          }
        ];
      };
      reservedKey = with' {
        wants = [
          {
            key = "pid";
            port = 1;
          }
        ];
      };
      idFieldKey = with' {
        wants = [
          {
            key = "id";
            port = 1;
          }
        ];
      };
      repeated = with' { wants = common.wants ++ [ (builtins.head common.wants) ]; };
      badPort = with' {
        wants = [
          {
            key = "web";
            port = 70000;
          }
        ];
      };
      labelEquals = with' {
        wants = [
          {
            key = "web";
            label = "a=b";
            port = 1;
          }
        ];
      };
      unknownPin = with' { pins = [ "smtp" ]; };
      span = with' { span = 0; };
      strictVariable = with' { strictVariable = "lower"; };
      product = portLease.tool {
        inherit pkgs;
        product = "Stub Nix";
      };
      idField = portLease.tool {
        inherit pkgs;
        product = "stub-nix";
        idField = "moved";
      };
      probePath = portLease.tool {
        inherit pkgs;
        product = "stub-nix";
        probePath = "no-slash";
      };
    };
  };
}
