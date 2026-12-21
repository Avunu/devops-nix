# Browser tests with Playwright (docs/library.md, Browser tests;
# docs/conventions.md, Browser tests): one way for every product to package a
# project's own suite and run it in CI, in a preview and on a schedule inside
# the application's own host or container.
#
#   mkSuite      a project's suite as a command, `<name>-e2e`, with nixpkgs'
#                Playwright and Chromium, never a download
#   nixosModule  services.e2e.suites.<name>: a timer that runs a suite, keeps
#                what failed and writes node_exporter metrics
#   kit          the runner's side (lib/playwright/kit): the config wrapper,
#                the reporters, the Node half of E2E_RESOLVE
#
# Tests: checks/lib-playwright.nix (the kit, the version check) and
# checks/lib-playwright-run.nix (a VM: a suite on its timer, against a
# loopback TLS listener under a public name).
#
# The suite's own config stays a plain Playwright config, which a developer
# runs with `npx playwright test` as before. The command loads it through a
# config it writes beside it (kit/wrap.mjs), which takes everything that
# differs between a laptop, CI and a schedule from E2E_* variables.
{ lib }:
let
  hardening = import ../nixos/hardening.nix { inherit lib; };

  kit = ./kit;

  # What is never copied with a suite: what installs, runs and reports leave.
  defaultExcludes = [
    ".git"
    "node_modules"
    "test-results"
    "playwright-report"
    "blob-report"
    "e2e-output"
    ".auth"
  ];

  # Chromium's headless shell, which Playwright launches for a headless
  # run, and nothing else: no full Chromium (a headed run or
  # `channel: "chromium"` passes `browsers`), no Firefox or WebKit. With
  # fonts, so a failure's screenshot shows its text; nixpkgs' default
  # fontconfig for the browsers has none.
  defaultBrowsers =
    pkgs:
    pkgs.playwright-driver.selectBrowsers {
      withChromium = false;
      withFirefox = false;
      withWebkit = false;
      fontconfig_file = pkgs.makeFontsConf {
        fontDirectories = [
          pkgs.dejavu_fonts
          pkgs.liberation_ttf
        ];
      };
    };

  # "1.64.1" -> "1.64".
  minor = version: lib.concatStringsSep "." (lib.take 2 (lib.splitString "." version));

  # The @playwright/test a target's npm lock installs, or null: the other
  # managers' locks are not read, and a suite without the package has none.
  lockedVersion =
    dir:
    let
      lock = dir + "/package-lock.json";
    in
    if builtins.pathExists lock then
      (lib.importJSON lock).packages."node_modules/@playwright/test".version or null
    else
      null;

  # Refuses a lock whose @playwright/test is another minor than nixpkgs'. The
  # command always runs nixpkgs' copy, but a developer's `npx playwright test`
  # runs the locked one, and the two should agree on what a test can call.
  versionCheck =
    {
      label,
      name,
      dir,
      playwright,
    }:
    let
      locked = lockedVersion dir;
    in
    if locked == null || minor locked == minor playwright.version then
      true
    else
      throw "${label}: the ${name} suite locks @playwright/test ${locked}, and the browsers are Playwright ${playwright.version}'s (nixpkgs); run `npm install --save-exact --save-dev @playwright/test@${playwright.version}` in its directory";

  mkSuite =
    {
      pkgs,
      # The product, for messages (odoo-nix).
      label,
      # The suite's name: the command is <name>-e2e, the metrics' `suite` label.
      name,
      # The tree the suite is in (a path, such as the project's ./.), and
      # the suite's directory in it: the one with its Playwright config (and
      # its package.json, if it has one).
      workspace,
      root ? ".",
      # Other paths of the tree the suite reads, relative to it: copied to the
      # same place, so a relative path from the suite still finds them.
      include ? [ ],
      # Names never copied, as well as defaultExcludes (a build's output).
      exclude ? [ ],
      config ? "playwright.config.ts",
      # The target's node_modules (lib.node.modules), or null for a suite
      # that needs nothing but Playwright.
      nodeModules ? null,
      nodejs ? pkgs.nodejs,
      playwright ? pkgs.playwright-test,
      browsers ? defaultBrowsers pkgs,
      # Whether a locked @playwright/test of another minor is refused.
      strictVersion ? true,
    }:
    let
      dir = if root == "." then workspace else workspace + "/${root}";
      excluded = defaultExcludes ++ exclude;
      copy =
        rel:
        builtins.path {
          name = lib.strings.sanitizeDerivationName "${name}-e2e-${baseNameOf rel}";
          path = if rel == "." then workspace else workspace + "/${rel}";
          filter = path: _: !(builtins.elem (baseNameOf path) excluded);
        };

      # The target's node_modules with Playwright swapped for nixpkgs': one
      # copy loaded by the runner and the specs alike. Two copies make every
      # test.* call throw at load time, and the run passes having collected
      # no test at all.
      modules = pkgs.runCommand "${name}-e2e-node-modules" { } ''
        mkdir -p $out/node_modules/@playwright
        ${lib.optionalString (nodeModules != null) ''
          for e in ${nodeModules}/node_modules/* ${nodeModules}/node_modules/.[!.]*; do
            [ -e "$e" ] || [ -L "$e" ] || continue
            case "''${e##*/}" in
              playwright | playwright-core | @playwright) ;;
              *) ln -s "$e" "$out/node_modules/''${e##*/}" ;;
            esac
          done
          for e in ${nodeModules}/node_modules/@playwright/*; do
            [ -e "$e" ] || continue
            [ "''${e##*/}" = test ] || ln -s "$e" "$out/node_modules/@playwright/''${e##*/}"
          done
        ''}
        ln -s ${playwright}/lib/node_modules/@playwright/test $out/node_modules/@playwright/test
        ln -s ${playwright}/lib/node_modules/playwright $out/node_modules/playwright
        ln -s ${playwright}/lib/node_modules/playwright-core $out/node_modules/playwright-core
      '';

      # The suite's config, loaded through kit/wrap.mjs. .mts, so it is a
      # module whatever the suite's package.json says.
      runnerConfig = pkgs.writeText "e2e.runner.config.mts" ''
        import * as suite from "./${config}";
        import {wrap} from "${kit}/wrap.mjs";
        const base = suite.default?.default ?? suite.default;
        export default wrap(base);
      '';

      tree = pkgs.runCommand "${name}-e2e-tree" { } ''
        mkdir -p $out/${lib.escapeShellArg root}
        cp -R --no-preserve=mode ${copy root}/. $out/${lib.escapeShellArg root}/
        ${lib.concatMapStrings (rel: ''
          mkdir -p "$(dirname $out/${lib.escapeShellArg rel})"
          cp -R --no-preserve=mode ${copy rel} $out/${lib.escapeShellArg rel}
        '') include}
        test -e $out/${lib.escapeShellArg root}/${lib.escapeShellArg config} || {
          echo "${label}: the ${name} suite has no ${config} in ${root}" >&2
          exit 1
        }
        ln -s ${modules}/node_modules $out/${lib.escapeShellArg root}/node_modules
        cp ${runnerConfig} $out/${lib.escapeShellArg root}/e2e.runner.config.mts
      '';

      command = pkgs.writeShellApplication {
        name = "${name}-e2e";
        runtimeInputs = [
          nodejs
          pkgs.coreutils
        ];
        text = ''
          # The suite runs in a writable copy: a run writes beside its specs
          # (a setup project's saved sign-ins). E2E_WORK_DIR keeps the copy.
          work=''${E2E_WORK_DIR:-}
          if [ -z "$work" ]; then
            work=$(mktemp -d)
            trap 'rm -rf "$work"' EXIT
          fi
          rm -rf "$work/tree"
          mkdir -p "$work"
          cp -R --no-preserve=mode ${tree} "$work/tree"

          export E2E_SUITE_NAME=''${E2E_SUITE_NAME:-${name}}
          E2E_OUTPUT_DIR=$(realpath -m "''${E2E_OUTPUT_DIR:-e2e-output}")
          export E2E_OUTPUT_DIR
          export PLAYWRIGHT_BROWSERS_PATH=${browsers}
          export PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD=1
          export PLAYWRIGHT_SKIP_VALIDATE_HOST_REQUIREMENTS=true
          export NODE_OPTIONS="--require ${kit}/resolve.cjs ''${NODE_OPTIONS:-}"

          cd "$work/tree/"${lib.escapeShellArg root}
          status=0
          node node_modules/@playwright/test/cli.js test --config e2e.runner.config.mts "$@" || status=$?
          exit "$status"
        '';
      };
    in
    assert
      !strictVersion
      || versionCheck {
        inherit label name dir;
        inherit playwright;
      };
    command.overrideAttrs (old: {
      passthru = (old.passthru or { }) // {
        inherit
          tree
          modules
          browsers
          playwright
          ;
        suiteName = name;
      };
    });

  # services.e2e.suites.<name>: a suite on a timer, in the host or container
  # its application runs in.
  nixosModule =
    {
      config,
      lib,
      pkgs,
      ...
    }:
    let
      cfg = config.services.e2e;
      stateDir = name: "/var/lib/e2e/${name}";

      # The run's <name>.prom into metricsDir, as a temporary file then a rename
      # so the collector never reads half of one. Nothing to copy (a run that
      # never reported) leaves the last one, whose timestamp then ages.
      publishMetrics =
        name: suite:
        pkgs.writeShellScript "e2e-${name}-metrics" ''
          set -eu
          src=${stateDir name}/metrics/${name}.prom
          [ -f "$src" ] || exit 0
          ${pkgs.coreutils}/bin/mkdir -p ${lib.escapeShellArg suite.metricsDir}
          dst=${lib.escapeShellArg suite.metricsDir}/${name}.prom
          ${pkgs.coreutils}/bin/install -m 0644 "$src" "$dst.tmp"
          ${pkgs.coreutils}/bin/mv -f "$dst.tmp" "$dst"
        '';

      run =
        name: suite:
        pkgs.writeShellApplication {
          name = "e2e-${name}-run";
          runtimeInputs = [
            pkgs.coreutils
            pkgs.findutils
            pkgs.util-linux
          ];
          text = ''
            state=${stateDir name}
            exec 9>"$state/run.lock"
            if ! flock --nonblock 9; then
              echo "e2e-${name}: another run holds $state/run.lock; skipping" >&2
              exit 0
            fi

            stamp=$(date -u +%Y-%m-%dT%H-%M-%SZ)
            out="$state/runs/$stamp"
            mkdir -p "$out" "$state/home"
            export HOME="$state/home"
            export E2E_OUTPUT_DIR="$out"
            export E2E_WORK_DIR="$state/work"

            status=0
            ${lib.getExe suite.package} ${lib.escapeShellArgs suite.extraArgs} || status=$?

            # A run that reported is the unit's success whatever the tests
            # found: the metrics say that. One that did not (a config error,
            # a crash) fails the unit.
            if [ ! -e "$out/summary.json" ]; then
              echo "e2e-${name}: the run left no summary (exit $status)" >&2
              exit 1
            fi
            if [ "$status" -eq 0 ]; then
              # Nothing to look at: keep the summary only.
              rm -rf "$out/playwright-report" "$out/test-results"
            else
              ln -sfn "$out" "$state/runs/latest-failure"
            fi
            ln -sfn "$out" "$state/runs/latest"

            find "$state/runs" -mindepth 1 -maxdepth 1 -type d \
              -mtime +${toString suite.retentionDays} -exec rm -rf {} +
          '';
        };

      suiteModule =
        { name, ... }:
        {
          options = {
            package = lib.mkOption {
              type = lib.types.package;
              description = "The suite, as lib.playwright.mkSuite builds it.";
            };
            baseURL = lib.mkOption {
              type = lib.types.str;
              example = "https://shop.example.com";
              description = "The address the tests open (E2E_BASE_URL). Keep the public one and send it to loopback with `resolve`.";
            };
            resolve = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              example = [ "shop.example.com=127.0.0.1" ];
              description = "host=address pairs (E2E_RESOLVE): the browser and the test process send the host to the address, on the same port, so the run never leaves the machine.";
            };
            block = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              example = [ "www.googletagmanager.com" ];
              description = "Hosts the browser never reaches (E2E_BLOCK): analytics a scheduled run would otherwise count.";
            };
            grep = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = "@prod";
              description = "The tag the tests that run here carry (E2E_GREP), or null for every test. Setup projects always run whole.";
            };
            schedule = lib.mkOption {
              type = lib.types.str;
              default = "*:0/30";
              description = "When to run, as systemd.time(7) OnCalendar.";
            };
            environmentFile = lib.mkOption {
              type = lib.types.nullOr lib.types.path;
              default = null;
              description = "A file of VAR=value lines for the suite: its sign-ins.";
            };
            metricsDir = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              example = "/var/lib/prometheus-node-exporter-text";
              description = ''
                Where <name>.prom goes for node_exporter's textfile collector. The run
                writes it in its own state directory; root copies it here after each
                run (ExecStopPost=+), so the directory may be shared and is never
                handed to the e2e user.
              '';
            };
            retentionDays = lib.mkOption {
              type = lib.types.ints.positive;
              default = 7;
              description = "How long a run's summary, and a failed run's report and traces, are kept under /var/lib/e2e/<name>/runs.";
            };
            timeout = lib.mkOption {
              type = lib.types.str;
              default = "30min";
              description = "How long a run may take (TimeoutStartSec).";
            };
            extraArgs = lib.mkOption {
              type = lib.types.listOf lib.types.str;
              default = [ ];
              example = [ "--project=chromium" ];
              description = "More arguments to `playwright test`.";
            };
            environment = lib.mkOption {
              type = lib.types.attrsOf lib.types.str;
              default = { };
              description = "More environment for the suite, not secret.";
            };
            name = lib.mkOption {
              type = lib.types.str;
              default = name;
              internal = true;
            };
          };
        };
    in
    {
      options.services.e2e.suites = lib.mkOption {
        type = lib.types.attrsOf (lib.types.submodule suiteModule);
        default = { };
        description = "Browser test suites run on a timer (lib.playwright).";
      };

      config = lib.mkIf (cfg.suites != { }) {
        users.users.e2e = {
          isSystemUser = true;
          group = "e2e";
          home = "/var/lib/e2e";
        };
        users.groups.e2e = { };

        systemd.tmpfiles.rules = lib.concatLists (
          lib.mapAttrsToList (
            name: suite:
            [
              "d ${stateDir name} 0750 e2e e2e -"
              "d ${stateDir name}/runs 0750 e2e e2e -"
            ]
            ++ lib.optional (suite.metricsDir != null) "d ${stateDir name}/metrics 0750 e2e e2e -"
          ) cfg.suites
        );

        systemd.services = lib.mapAttrs' (
          name: suite:
          lib.nameValuePair "e2e-${name}" {
            description = "Browser tests: ${name}";
            after = [ "network-online.target" ];
            wants = [ "network-online.target" ];
            environment = {
              E2E_MODE = "scheduled";
              E2E_SUITE_NAME = name;
              E2E_BASE_URL = suite.baseURL;
              E2E_RESOLVE = lib.concatStringsSep " " suite.resolve;
              E2E_BLOCK = lib.concatStringsSep " " suite.block;
            }
            // lib.optionalAttrs (suite.grep != null) { E2E_GREP = suite.grep; }
            // lib.optionalAttrs (suite.metricsDir != null) { E2E_METRICS_DIR = "${stateDir name}/metrics"; }
            // suite.environment;
            serviceConfig = {
              Type = "oneshot";
              User = "e2e";
              Group = "e2e";
              ExecStart = lib.getExe (run name suite);
              TimeoutStartSec = suite.timeout;
              EnvironmentFile = lib.mkIf (suite.environmentFile != null) suite.environmentFile;
              # As root, outside the sandbox ("+"): the metrics into a directory
              # the e2e user cannot write, whatever the run's outcome.
              ExecStopPost = lib.mkIf (suite.metricsDir != null) "+${publishMetrics name suite}";
              # Chromium's renderers are the memory; a run is not the
              # application, so it gives way first.
              OOMScoreAdjust = 500;
              Nice = 10;
            }
            // hardening {
              readWritePaths = [ (stateDir name) ];
              profiles = [ "chromium" ];
            };
          }
        ) cfg.suites;

        systemd.timers = lib.mapAttrs' (
          name: suite:
          lib.nameValuePair "e2e-${name}" {
            description = "Browser tests: ${name}";
            wantedBy = [ "timers.target" ];
            timerConfig = {
              OnCalendar = suite.schedule;
              RandomizedDelaySec = "1min";
            };
          }
        ) cfg.suites;
      };
    };
in
{
  inherit
    mkSuite
    nixosModule
    kit
    defaultBrowsers
    versionCheck
    lockedVersion
    defaultExcludes
    ;

}
