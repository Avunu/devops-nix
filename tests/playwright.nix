# lib.playwright in a VM (checks/lib-playwright-run.nix): a suite on its timer,
# as an application's host or container runs it. The site is nginx on a
# loopback TLS listener (127.0.0.1:443, a self-signed certificate) under a
# public name the machine cannot resolve, example.test, so every test that
# passes reached it through E2E_RESOLVE: the browser through Chromium's
# resolver rules, the test process through kit/resolve.cjs. tracker.test is
# mapped as well and blocked, so the one way the page's script is not run is
# the block.
#
#   site        E2E_GREP=@prod: the tagged tests and the setup project they
#               depend on; the run passes, keeps its summary only
#   everything  every test, one of which fails: the unit still succeeds, the
#               metrics say 0, and the report and its traces are kept
{ self, pkgs }:
let
  metrics = "/var/lib/e2e-metrics";

  cert = pkgs.runCommand "e2e-test-cert" { nativeBuildInputs = [ pkgs.openssl ]; } ''
    mkdir $out
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 \
      -subj /CN=example.test -addext "subjectAltName=DNS:example.test,DNS:tracker.test" \
      -keyout $out/key.pem -out $out/cert.pem
  '';

  site = pkgs.runCommand "e2e-test-site" { } ''
    mkdir $out
    cat > $out/index.html <<'HTML'
    <!doctype html><title>e2e</title>
    <h1>Hello from the loopback</h1>
    <script src="https://tracker.test/t.js"></script>
    HTML
    echo 'window.tracked = true;' > $out/t.js
  '';

  suite = self.lib.playwright.mkSuite {
    inherit pkgs;
    label = "nix-devops";
    name = "fixture";
    workspace = ./fixtures/playwright/suite;
  };

  common = {
    package = suite;
    baseURL = "https://example.test";
    resolve = [
      "example.test=127.0.0.1"
      "tracker.test=127.0.0.1"
    ];
    block = [ "tracker.test" ];
    metricsDir = metrics;
  };
in
{
  nodes.machine = {
    imports = [ self.lib.playwright.nixosModule ];
    virtualisation.memorySize = 3072;
    virtualisation.cores = 2;

    services.nginx = {
      enable = true;
      virtualHosts.loopback = {
        serverName = "example.test";
        serverAliases = [ "tracker.test" ];
        listen = [
          {
            addr = "127.0.0.1";
            port = 443;
            ssl = true;
          }
        ];
        onlySSL = true;
        sslCertificate = "${cert}/cert.pem";
        sslCertificateKey = "${cert}/key.pem";
        root = site;
        locations."= /api.json".extraConfig = ''
          default_type application/json;
          return 200 '{"host":"$host"}';
        '';
      };
    };

    services.e2e.suites = {
      site = common;
      everything = common // {
        grep = null;
      };
    };
  };

  testScript = ''
    import json

    machine.wait_for_unit("nginx.service")
    machine.wait_for_unit("timers.target")

    with subtest("each suite has a timer"):
        timers = machine.succeed("systemctl list-timers --all --no-legend")
        assert "e2e-site.timer" in timers, timers
        assert "e2e-everything.timer" in timers, timers

    with subtest("@prod: the tagged tests and their setup pass, under the public name"):
        machine.succeed("systemctl start e2e-site.service")
        prom = machine.succeed("cat ${metrics}/site.prom")
        print(prom)
        assert 'e2e_last_run_success{suite="site"} 1' in prom, prom
        assert 'e2e_tests{suite="site",project="chromium",result="passed"} 3' in prom, prom
        # Root copies it there: the shared directory is never the e2e user's.
        machine.succeed("stat -c '%U %a' ${metrics} | grep -x 'root 755'")
        machine.succeed("stat -c '%U %a' ${metrics}/site.prom | grep -x 'root 644'")
        assert 'e2e_tests{suite="site",project="setup",result="passed"} 1' in prom, prom
        summary = json.loads(machine.succeed("cat /var/lib/e2e/site/runs/latest/summary.json"))
        assert summary["totals"]["failed"] == 0, summary
        assert summary["suite"] == "site", summary
        # A run that passed keeps its summary only.
        machine.fail("test -e /var/lib/e2e/site/runs/latest/playwright-report")
        machine.fail("test -e /var/lib/e2e/site/runs/latest-failure")

    with subtest("every test: one fails, the unit succeeds, the report is kept"):
        machine.succeed("systemctl start e2e-everything.service")
        prom = machine.succeed("cat ${metrics}/everything.prom")
        print(prom)
        assert 'e2e_last_run_success{suite="everything"} 0' in prom, prom
        assert 'e2e_tests{suite="everything",project="chromium",result="failed"} 1' in prom, prom
        summary = json.loads(machine.succeed("cat /var/lib/e2e/everything/runs/latest-failure/summary.json"))
        assert summary["failures"][0]["title"].endswith("fails, and is not for production"), summary
        machine.succeed("test -s /var/lib/e2e/everything/runs/latest-failure/playwright-report/index.html")
        machine.succeed("find /var/lib/e2e/everything/runs/latest-failure/test-results -name trace.zip | grep -q .")

    with subtest("a second run while one holds the lock skips"):
        machine.succeed("flock /var/lib/e2e/site/run.lock -c 'systemctl start e2e-site.service'")
  '';
}
