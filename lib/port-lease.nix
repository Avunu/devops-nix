# A development shell's TCP ports leased at `devenv up` and held while its
# processes run (docs/library.md, Development shell; docs/conventions.md,
# Ports): frappe-nix's lib/port-lease.{nix,py} and lib/port-lease-ready.sh, with
# the product's names passed in. python/port_lease.py says how a lease works.
#
# lib.ports fixes each port at evaluation, and devenv's own allocator is the
# identity under its flake integration (src/modules/processes.nix), so two
# checkouts that hash to the same offset both evaluate the same ports. A lease
# makes those the preferred ports: the holder process, first to start, claims
# each one host-wide (or the next free one, unless strict), writes
# <runtime>/<product>/ports.json, and holds the claims until it stops; the
# processes that bind the ports start after it and read them back (`read`).
#
#   lease = lib.portLease.mk {
#     inherit pkgs;
#     product = "stub-nix";
#     runtime = config.devenv.runtime;
#     id = "${name}/${baseNameOf config.devenv.runtime}";
#     inherit name;
#     root = config.devenv.root;
#     wants = [ { key = "web"; port = config.stub-nix.ports.web; } ];
#   };
#   processes.<product>-ports.exec = lease.hold { exec = true; };
#   processes.<product>-ports.ready.exec = lease.ready;
#   processes.web.exec = "exec server --port ${lease.read "web"}";
{ lib }:
let
  pythonLib = import ./python { inherit lib; };

  # ports.json's own keys (python/port_lease.py, RESERVED).
  reserved = [
    "name"
    "root"
    "pid"
    "runtime"
    "preferred"
    "moved"
    "identity"
  ];

  matches = re: s: builtins.isString s && builtins.match re s != null;
  fail = what: msg: throw "lib.portLease.${what}: ${msg}";
in
rec {
  # `<product>-port-lease {hold,ready,show,who}`: python/port_lease.py on the
  # minimal interpreter, isolated (lib.python.command). It is the first process
  # every `devenv up` starts, and the check before it.
  #
  #   product    the product's name, <p>-nix: the claims' namespace, the lease
  #              directory under the runtime, the message prefix and the
  #              <P>_PORT_LEASE_{BACKEND,DIR} variables
  #   noun       what the messages call one running copy ("project")
  #   idField    the key the holder's id is recorded under in ports.json and
  #              on its claims ("id"); @<IDFIELD>@ in a rendered template
  #   holder     the holder process's name, in its messages (<product>-ports)
  #   probePath  null, or an HTTP path the leased web server answers the id
  #              on, which `who` then asks
  tool =
    {
      pkgs,
      product,
      noun ? "project",
      idField ? "id",
      holder ? "${product}-ports",
      probePath ? null,
      python ? pkgs.python3Minimal,
    }:
    if !(matches "[a-z][a-z0-9-]*" product) then
      fail "tool" "product ${builtins.toJSON product} is not a lower-case name"
    else if !(matches "[a-z][a-z0-9_]*" idField) || lib.elem idField reserved then
      fail "tool" "idField ${builtins.toJSON idField} is not a lower-case key, or is one of ports.json's own (${lib.concatStringsSep ", " reserved})"
    else if probePath != null && !(matches "/[^[:space:]]*" probePath) then
      fail "tool" "probePath ${builtins.toJSON probePath} is not an absolute HTTP path"
    else
      pythonLib.command {
        inherit pkgs python;
        name = "${product}-port-lease";
        modules = builtins.path {
          name = "port-lease";
          path = ../python;
          filter = path: _type: baseNameOf path == "port_lease.py";
        };
        imports = "import port_lease";
        main = ''
          port_lease.main(
              sys.argv[1:],
              product=${builtins.toJSON product},
              noun=${builtins.toJSON noun},
              id_field=${builtins.toJSON idField},
              holder=${builtins.toJSON holder},
              probe_path=${if probePath == null then "None" else builtins.toJSON probePath},
          )'';
        passthru = {
          inherit
            product
            noun
            idField
            holder
            probePath
            ;
        };
      };

  # `<product>-lease-ready RUNTIME`: exit 0 when the lease is up, 1 when it is
  # not, as `<product>-port-lease ready` decides it, without starting Python:
  # <runtime>/<product>/ports.json is there, and the holder that wrote it still
  # holds ports.lock. A holder keeps an exclusive flock on it while it runs, so
  # a shared one is refused then; the kernel drops it however the holder ends.
  # The readiness probe and the waits poll it several times a second while a
  # shell starts, a few milliseconds each. pkgs.flock (discoteq's) on Linux and
  # darwin alike, so the exit codes are one program's everywhere.
  readyTool =
    { pkgs, product }:
    pkgs.writeShellApplication {
      name = "${product}-lease-ready";
      runtimeInputs = [ pkgs.flock ];
      text = ''
        dir="''${1:?usage: ${product}-lease-ready RUNTIME}/${product}"
        [ -s "$dir/ports.json" ] || exit 1
        # Read-only, so a check never creates the lock file.
        { exec 9< "$dir/ports.lock"; } 2> /dev/null || exit 1
        # 75 when the shared lock is refused: the holder has it. 0 means it was
        # free, anything else that the check itself failed; neither is a lease.
        rc=0
        flock --nonblock --shared --conflict-exit-code 75 9 || rc=$?
        [ "$rc" = 75 ]
      '';
    };

  # `KEY[/LABEL]=HOST:PORT`, the tool's argument for one entry of `wants`.
  wantArg =
    {
      key,
      label ? key,
      host ? "127.0.0.1",
      port,
    }:
    "${key}/${label}=${host}:${toString port}";

  # One shell's lease: every piece a devenv module wires in.
  #
  #   runtime         where the lease lives, a literal path (config.devenv.runtime;
  #                   relative to the working directory if relative):
  #                   <runtime>/<product>/{ports.json,ports.lock}
  #   id              this checkout's id, recorded in ports.json and on the
  #                   claims (a name and the runtime's base name tell two
  #                   checkouts of one project apart)
  #   name, root      the project's name and checkout, in messages and `who`
  #   wants           [ { key, label ? key, host ? "127.0.0.1", port } ]: the
  #                   preferred ports. `key` (lower case, [a-z0-9_]) is the
  #                   ports.json key; `label` what messages call it
  #   span            ports tried past each preferred one, it included (100)
  #   strict          try only the preferred ports (fixed ones: a port on a
  #                   command line at evaluation cannot move)
  #   strictVariable  null, or a variable read when the holder starts: 1, true
  #                   or yes makes the lease strict; 0, false or no lifts
  #                   `strict` when `relaxable`
  #   pins            keys tried at their preferred port alone
  #   hints           lines a strict refusal ends with: how to pick other ports
  #   pinHints        lines before those when a pinned port is refused
  #   render          [ { template, out ? null } ]: files written before
  #                   ports.json with @<KEY>_PORT@ and @<IDFIELD>@ filled in
  #                   (out null: <runtime>/<product>/<template's name>)
  #   noun, idField, holder, probePath, python: `tool`'s
  #
  # Returns:
  #
  #   tool, readyTool  the packages; `command`, `<product>-ports`, for the shell
  #   dir, file        <runtime>/<product> and its ports.json
  #   ready            the readiness check, a command line
  #   hold { exec ? false, dryRun ? false }
  #                    the holder's shell: `exec` for the process, `dryRun` for
  #                    the check before `devenv up` (it holds nothing)
  #   read KEY         KEY's leased port, a command substitution for a process's
  #                    command line or probe (inside double quotes is fine)
  #   preferred        { KEY = port; }
  #   args             the tool's KEY/LABEL=HOST:PORT arguments
  mk =
    {
      pkgs,
      product,
      runtime,
      id,
      name,
      root,
      wants,
      span ? 100,
      strict ? false,
      strictVariable ? null,
      relaxable ? true,
      pins ? [ ],
      hints ? [ ],
      pinHints ? [ ],
      render ? [ ],
      noun ? "project",
      idField ? "id",
      holder ? "${product}-ports",
      probePath ? null,
      python ? pkgs.python3Minimal,
    }:
    let
      keys = map (w: w.key or null) wants;
      badKeys = lib.filter (
        k: !(matches "[a-z][a-z0-9_]*" k) || lib.elem k reserved || k == idField
      ) keys;
      repeated = lib.filter (k: lib.count (x: x == k) keys > 1) (lib.unique keys);
      badWants = lib.filter (
        w:
        !(builtins.isInt (w.port or null) && w.port >= 1 && w.port <= 65535)
        || lib.hasInfix "=" (w.label or "")
        || (w.host or "127.0.0.1") == ""
      ) wants;
      unknownPins = lib.filter (k: !(lib.elem k keys)) pins;
      escaped = lib.escapeShellArg;
      args = map wantArg wants;
      tool' = tool {
        inherit
          pkgs
          product
          noun
          idField
          holder
          probePath
          python
          ;
      };
      readyTool' = readyTool { inherit pkgs product; };
      dir = "${runtime}/${product}";
      file = "${dir}/ports.json";
      jq = lib.getExe pkgs.jq;
    in
    if wants == [ ] then
      fail "mk" "wants is empty"
    else if badKeys != [ ] then
      fail "mk" "port keys ${builtins.toJSON badKeys} are not lower-case [a-z0-9_] names, or are ports.json's own (${
        lib.concatStringsSep ", " (reserved ++ [ idField ])
      })"
    else if repeated != [ ] then
      fail "mk" "port keys ${builtins.toJSON repeated} are repeated"
    else if badWants != [ ] then
      fail "mk" "wants ${builtins.toJSON badWants}: a port is 1 to 65535, a label has no \"=\", a host is not empty"
    else if unknownPins != [ ] then
      fail "mk" "pins ${builtins.toJSON unknownPins} are not keys of wants"
    else if !(builtins.isInt span && span >= 1) then
      fail "mk" "span ${builtins.toJSON span} is not a whole number from 1"
    else if strictVariable != null && !(matches "[A-Z_][A-Z0-9_]*" strictVariable) then
      fail "mk" "strictVariable ${builtins.toJSON strictVariable} is not an environment variable's name"
    else if runtime == "" then
      fail "mk" "runtime is empty"
    else
      {
        tool = tool';
        readyTool = readyTool';
        inherit dir file args;
        preferred = lib.listToAttrs (map (w: lib.nameValuePair w.key w.port) wants);

        ready = "${lib.getExe readyTool'} ${escaped runtime}";

        read = key: "$(${jq} -er ${escaped ".${key}"} ${escaped file})";

        hold =
          {
            exec ? false,
            dryRun ? false,
          }:
          lib.concatStringsSep "\n" (
            [ "_port_lease_strict=${lib.optionalString strict "--strict"}" ]
            ++ lib.optional (strictVariable != null) ''
              case "''${${strictVariable}:-}" in
                1 | true | yes) _port_lease_strict=--strict ;;
                0 | false | no) ${if relaxable then "_port_lease_strict=" else ":"} ;;
              esac''
            ++ [
              (lib.concatStringsSep " " (
                [
                  "${lib.optionalString exec "exec "}${lib.getExe tool'} hold"
                ]
                ++ lib.optional dryRun "--dry-run"
                ++ [
                  "$_port_lease_strict"
                  "--runtime ${escaped runtime}"
                  "--id ${escaped id}"
                  "--name ${escaped name}"
                  "--root ${escaped (toString root)}"
                  "--span ${toString span}"
                ]
                ++ map (k: "--pin ${escaped k}") pins
                ++ map (h: "--hint ${escaped h}") hints
                ++ map (h: "--pin-hint ${escaped h}") pinHints
                ++ map (r: "--render ${escaped "${toString r.template}=${toString (r.out or "")}"}") render
                ++ map escaped args
              ))
            ]
          );

        # `<product>-ports [--json | KEY]`: the leased ports while the shell's
        # processes run, else the preferred ones (exit 3); `who PORT`, which
        # checkout (or what) holds a port; `--path`, where ports.json is.
        command = pkgs.writeShellApplication {
          name = "${product}-ports";
          text = ''
            lease=${lib.getExe tool'}
            case "''${1:-}" in
              who)
                shift
                exec "$lease" who "$@"
                ;;
              --path)
                echo ${escaped file}
                ;;
              -h | --help)
                echo "usage: ${product}-ports [--json | KEY]          the ports this ${noun} serves on (exit 3: not up)"
                echo "       ${product}-ports who PORT [--host HOST]  which ${noun}, or what, holds PORT"
                echo "       ${product}-ports --path                  where ports.json is"
                ;;
              *)
                exec "$lease" show --runtime ${escaped runtime} ${
                  lib.concatMapStringsSep " " (w: escaped "--preferred=${w.key}=${toString w.port}") wants
                } "$@"
                ;;
            esac
          '';
        };
      };
}
