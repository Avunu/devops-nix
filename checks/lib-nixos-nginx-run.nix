# lib.nixos.nginx.vhost, run: nginx with a virtual host's extraConfig in front of an
# application that is up, that is down, and that answers 502 itself. Who gets the
# maintenance page depends on how nginx carries a status through an error_page,
# a named location and an internal redirect, which no reading of the text settles.
{ pkgs, self }:
let
  inherit (self.lib.nixos) nginx;
  checks = self.lib.checks.mk {
    inherit pkgs;
    product = "nix-devops";
  };

  conf = pkgs.writeText "nginx.conf" ''
    daemon off;
    pid nginx.pid;
    error_log stderr;
    events { }
    http {
      access_log off;
      default_type text/plain;
      client_body_temp_path body;
      proxy_temp_path proxy;
      fastcgi_temp_path fastcgi;
      uwsgi_temp_path uwsgi;
      scgi_temp_path scgi;
      server {
        listen 127.0.0.1:18080;
        ${(nginx.vhost { }).extraConfig}
        location / { proxy_pass http://127.0.0.1:18081; }
      }
      server {
        listen 127.0.0.1:18082;
        ${(nginx.vhost { backSoon = false; }).extraConfig}
        location / { proxy_pass http://127.0.0.1:18081; }
      }
    }
  '';
  app = pkgs.writeText "app.conf" ''
    daemon off;
    pid app.pid;
    error_log stderr;
    events { }
    http {
      access_log off;
      client_body_temp_path body;
      proxy_temp_path proxy;
      fastcgi_temp_path fastcgi;
      uwsgi_temp_path uwsgi;
      scgi_temp_path scgi;
      server {
        listen 127.0.0.1:18081;
        location / { return 200 "the application"; }
        location /own-502 { return 502 "its own"; }
      }
    }
  '';
in
checks.script "lib-nixos-nginx-run"
  {
    tools = [
      pkgs.curl
      pkgs.nginx
    ];
  }
  ''
    mkdir front app
    nginx -e stderr -p "$PWD/front" -c ${conf} 2> front.log &
    page='Accept: text/html,application/xhtml+xml,*/*;q=0.8'

    # ask WHAT STATUS TEXT CURL-ARGS...: the status, and a text the body has.
    ask() {
      local what=$1 status=$2 text=$3 got
      shift 3
      got=$(curl -sS -o body.txt -D head.txt -w '%{http_code}' "$@")
      if [ "$got" != "$status" ] || ! grep -qF -- "$text" body.txt; then
        echo "$what: $got, not $status with '$text'" >&2
        cat head.txt body.txt front.log >&2
        exit 1
      fi
      echo "ok: $what"
    }
    # up URL: wait until something answers there, whatever it says.
    up() {
      for _ in $(seq 100); do
        curl -s -o /dev/null "$1" && return
        sleep 0.2
      done
      echo "nothing at $1" >&2
      cat ./*.log >&2
      exit 1
    }
    up http://127.0.0.1:18080/

    down() {
      ask "a page, with the application down" 503 "performing routine maintenance" -H "$page" 'http://127.0.0.1:18080/any/path?q=1'
      grep -qi '^content-type: text/html' head.txt
      grep -qi '^retry-after: 10' head.txt
      grep -qi '^cache-control: no-store' head.txt
      ask "a form sent" 503 "performing routine maintenance" -H "$page" -d a=b http://127.0.0.1:18080/web/login
      # Odoo's web client reads 502, and no other status, as a lost connection it retries.
      ask "a client's call" 502 "502 Bad Gateway" -H 'Content-Type: application/json' -d '{}' http://127.0.0.1:18080/web/dataset/call_kw
      ask "a client that names JSON" 502 "502 Bad Gateway" -H 'Accept: application/json' http://127.0.0.1:18080/api
      ask "a virtual host without it" 502 "502 Bad Gateway" -H "$page" http://127.0.0.1:18082/
    }
    down

    nginx -e stderr -p "$PWD/app" -c ${app} 2> app.log &
    pid=$!
    up http://127.0.0.1:18081/
    # nginx may still hold the upstream for failed, for its fail_timeout of 10 s.
    for _ in $(seq 60); do
      [ "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:18080/)" = 200 ] && break
      sleep 0.5
    done
    ask "a page, with the application up" 200 "the application" -H "$page" http://127.0.0.1:18080/
    ask "the application's own 502" 502 "its own" -H "$page" http://127.0.0.1:18080/own-502
    # Its location is internal: with the application up, that path is a 404 to a client.
    ask "the page by its path" 404 "404" -H "$page" http://127.0.0.1:18080/.back-soon.html

    kill "$pid"
    wait "$pid" || true
    down
  ''
