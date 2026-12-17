# Mailpit's command line, for a development shell's `processes.mailpit.exec`
# (docs/library.md, Development shell). Each product used to write its own,
# because devenv's services.mailpit takes its ports at evaluation only and
# quotes them: frappe-nix reads ports leased at `devenv up`, odoo-nix reads
# them from the environment. Three copies drifted: one kept `--db-file`, an
# alias Mailpit 1.34 dropped, and its bench stopped starting. One command,
# built here and run by checks/lib-mailpit.nix against the Mailpit this
# flake's nixpkgs ships, keeps the flags in step with the binary.
#
# Every value (database, smtp, ui, pop3.*) is a piece of shell expanded inside
# double quotes when the process starts: a fixed "127.0.0.1:1025", an
# environment variable ("$MAILPIT_SMTP_HOST:$MAILPIT_SMTP_PORT") or a command
# substitution reading a leased port ("127.0.0.1:$(jq -er .smtp ports.json)").
# A value with a double quote, a backtick or a newline is refused at
# evaluation, since it would end the quoting.
{ lib }:

rec {
  # The arguments after the binary, as a list of shell words.
  #
  #   database   the SQLite file (`--database`); its directory must exist
  #   smtp       the SMTP listener, <host>:<port>
  #   ui         the web UI and API listener, <host>:<port> (`--listen`)
  #   pop3       null, or { listen; authFile; }: Mailpit's POP3 server, which
  #              runs only with an auth file (`--pop3-auth-file`)
  #   extraArgs  more arguments, each passed as one literal word
  args =
    {
      database,
      smtp,
      ui,
      pop3 ? null,
      extraArgs ? [ ],
    }:
    let
      quoted =
        what: value:
        lib.throwIf
          (lib.any (c: lib.hasInfix c value) [
            ''"''
            "`"
            "\n"
          ])
          "lib.mailpit: ${what} ${builtins.toJSON value} has a double quote, a backtick or a newline"
          ''"${value}"'';
    in
    [
      "--database ${quoted "database" database}"
      "--smtp ${quoted "smtp" smtp}"
      "--listen ${quoted "ui" ui}"
    ]
    ++ lib.optionals (pop3 != null) [
      "--pop3 ${quoted "pop3.listen" pop3.listen}"
      "--pop3-auth-file ${quoted "pop3.authFile" (toString pop3.authFile)}"
    ]
    ++ map lib.escapeShellArg extraArgs;

  # `exec <mailpit> <args>`, one line, for `processes.mailpit.exec`. A product
  # that runs something first (a start stamp) puts it in front.
  #
  #   lib.mailpit.command {
  #     inherit pkgs;
  #     database = "$DEVENV_STATE/mailpit.db";
  #     smtp = "127.0.0.1:$MAILPIT_SMTP_PORT";
  #     ui = "127.0.0.1:$MAILPIT_HTTP_PORT";
  #   }
  command =
    {
      pkgs,
      package ? pkgs.mailpit,
      ...
    }@arguments:
    lib.concatStringsSep " " (
      [ "exec ${lib.getExe' package "mailpit"}" ]
      ++ args (
        removeAttrs arguments [
          "pkgs"
          "package"
        ]
      )
    );
}
