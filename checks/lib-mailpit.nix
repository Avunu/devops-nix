# lib.mailpit: the command line for each product's way of passing ports (fixed,
# environment, a leased port read at start), and the refusal of a value that
# would end its double quotes. checks/lib-mailpit-run.nix runs them.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  inherit (self.lib) mailpit;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  bin = lib.getExe' pkgs.mailpit "mailpit";
  refused = value: !(builtins.tryEval (builtins.deepSeq value value)).success;
in
checks.eval "lib-mailpit" {
  expected = {
    fixed = ''exec ${bin} --database "$DEVENV_STATE/mailpit.db" --smtp "127.0.0.1:1025" --listen "127.0.0.1:8025"'';
    environment = ''exec ${bin} --database "$DEVENV_STATE/mailpit.db" --smtp "$MAILPIT_SMTP_HOST:$MAILPIT_SMTP_PORT" --listen "127.0.0.1:$MAILPIT_HTTP_PORT"'';
    leased =
      ''exec ${bin} --database "$DEVENV_STATE/mailpit/db.sqlite3" --smtp "127.0.0.1:$(jq -er '.smtp' ports.json)" --listen "127.0.0.1:$(jq -er '.ui' ports.json)" --pop3 "127.0.0.1:1110" --pop3-auth-file "/run/pop3-auth" '--max=500' 'two words' '$HOME' ''
      + "''";
    refusals = {
      quote = true;
      backtick = true;
      newline = true;
    };
  };
  actual = {
    fixed = mailpit.command {
      inherit pkgs;
      database = "$DEVENV_STATE/mailpit.db";
      smtp = "127.0.0.1:1025";
      ui = "127.0.0.1:8025";
    };
    environment = mailpit.command {
      inherit pkgs;
      database = "$DEVENV_STATE/mailpit.db";
      smtp = "$MAILPIT_SMTP_HOST:$MAILPIT_SMTP_PORT";
      ui = "127.0.0.1:$MAILPIT_HTTP_PORT";
    };
    leased = mailpit.command {
      inherit pkgs;
      database = "$DEVENV_STATE/mailpit/db.sqlite3";
      smtp = "127.0.0.1:$(jq -er '.smtp' ports.json)";
      ui = "127.0.0.1:$(jq -er '.ui' ports.json)";
      pop3 = {
        listen = "127.0.0.1:1110";
        authFile = "/run/pop3-auth";
      };
      extraArgs = [
        "--max=500"
        "two words"
        "$HOME"
        ""
      ];
    };
    refusals = lib.mapAttrs (_: value: refused (mailpit.args value)) {
      quote = {
        database = ''a"b'';
        smtp = "x";
        ui = "y";
      };
      backtick = {
        database = "d";
        smtp = "`id`";
        ui = "y";
      };
      newline = {
        database = "d";
        smtp = "x";
        ui = "y";
        pop3 = {
          listen = "a\nb";
          authFile = "f";
        };
      };
    };
  };
}
