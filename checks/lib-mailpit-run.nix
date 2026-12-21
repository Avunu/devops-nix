# lib.mailpit, run: each way of passing ports (fixed, environment, a port read
# from a file at start, as a lease is) starts the Mailpit this flake's nixpkgs
# ships, takes a message over SMTP and lists it over the API; the leased one
# also serves POP3. A flag Mailpit drops or renames fails here, in this
# repository's CI, before a product's bump runs into it.
{ pkgs, self }:
let
  inherit (pkgs) lib;
  inherit (self.lib) mailpit;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };
  jq = lib.getExe pkgs.jq;
  pop3Auth = pkgs.writeText "pop3-auth" "dev:dev\n";

  shapes = {
    fixed = {
      ports = "18025 11025";
      exec = mailpit.command {
        inherit pkgs;
        database = "$DEVENV_STATE/mailpit.db";
        smtp = "127.0.0.1:11025";
        ui = "127.0.0.1:18025";
      };
    };
    environment = {
      ports = "18026 11026";
      exec = mailpit.command {
        inherit pkgs;
        database = "$DEVENV_STATE/mailpit.db";
        smtp = "$MAILPIT_SMTP_HOST:$MAILPIT_SMTP_PORT";
        ui = "127.0.0.1:$MAILPIT_HTTP_PORT";
      };
    };
    leased = {
      ports = "18027 11027";
      pop3 = 11127;
      exec = mailpit.command {
        inherit pkgs;
        database = "$DEVENV_STATE/mailpit/db.sqlite3";
        smtp = "127.0.0.1:$(${jq} -er '.smtp' $PORTS_FILE)";
        ui = "127.0.0.1:$(${jq} -er '.ui' $PORTS_FILE)";
        pop3 = {
          listen = "127.0.0.1:11127";
          authFile = pop3Auth;
        };
        extraArgs = [ "--max=500" ];
      };
    };
  };

  run =
    name: shape:
    let
      start = pkgs.writeShellScript "mailpit-${name}" shape.exec;
    in
    ''
      echo "== ${name}"
      export DEVENV_STATE="$TMPDIR/${name}"
      mkdir -p "$DEVENV_STATE/mailpit"
      read -r ui smtp <<<${lib.escapeShellArg shape.ports}
      export MAILPIT_SMTP_HOST=127.0.0.1 MAILPIT_SMTP_PORT=$smtp MAILPIT_HTTP_PORT=$ui
      export PORTS_FILE="$TMPDIR/${name}-ports.json"
      printf '{"ui": %s, "smtp": %s}\n' "$ui" "$smtp" > "$PORTS_FILE"
      ${start} > "$TMPDIR/${name}.log" 2>&1 &
      pid=$!
      for _ in $(seq 100); do
        curl -sf "http://127.0.0.1:$ui/api/v1/info" > /dev/null && break
        kill -0 "$pid" 2>/dev/null || { cat "$TMPDIR/${name}.log"; echo "${name}: mailpit exited" >&2; exit 1; }
        sleep 0.2
      done
      curl -sf "http://127.0.0.1:$ui/api/v1/info" > /dev/null || { cat "$TMPDIR/${name}.log"; echo "${name}: no UI on $ui" >&2; exit 1; }
      printf 'Subject: ${name}\r\n\r\nhello\r\n' |
        curl -sS --url "smtp://127.0.0.1:$smtp" --mail-from a@example.invalid --mail-rcpt b@example.invalid -T -
      total=$(curl -sf "http://127.0.0.1:$ui/api/v1/messages" | jq -r '.total')
      [ "$total" = 1 ] || { echo "${name}: $total messages, not 1" >&2; exit 1; }
      ${lib.optionalString (shape ? pop3) ''
        exec 3<>/dev/tcp/127.0.0.1/${toString shape.pop3}
        read -r -t 5 greeting <&3
        case "$greeting" in "+OK"*) ;; *) echo "${name}: POP3 said '$greeting'" >&2; exit 1 ;; esac
        exec 3>&-
      ''}
      [ -s "$DEVENV_STATE/mailpit.db" ] || [ -s "$DEVENV_STATE/mailpit/db.sqlite3" ] ||
        { echo "${name}: no database file" >&2; exit 1; }
      kill "$pid"
      wait "$pid" || true
    '';
in
checks.script "lib-mailpit-run" {
  tools = [
    pkgs.curl
    pkgs.jq
  ];
} (lib.concatStrings (lib.mapAttrsToList run shapes))
