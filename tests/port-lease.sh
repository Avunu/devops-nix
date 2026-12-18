#!/usr/bin/env bash
# lib.portLease over real sockets on loopback (python/port_lease.py): twenty
# holders started at once on one preferred port all get their own; the holder
# snippet lib.portLease.mk builds, run from two shells at once, leases two
# ports; a holder killed with SIGKILL frees its port and its ports.json stops
# counting, and the next holder on that runtime reclaims it; strict refuses and
# names the holder and the product's hints; a port held outside the product is
# skipped; ports.json, the rendered template, `ready`, `show`, `who` and the
# `<product>-ports` command; `<product>-lease-ready` agrees with `ready` at
# every step, and the runtime's lock admits one holder. Run once per backend:
# the abstract-socket claims (Linux) and the flock fallback (darwin), forced
# here. First, that the tool is isolated: neither PYTHONPATH nor its own
# directory is searched.
#
#   port-lease.sh <python> <base port> <product> <tool> <ready tool>
#                 <ports command> <snippet A> <snippet B>
#
# The snippets are lib.portLease.mk's `hold { exec = true; }` for runtimes
# `snippet-a` and `snippet-b`, relative, so they run in this script's work
# directory; both prefer <base port> + 400 and are strict unless
# <P>_STRICT_PORTS=0.
set -euo pipefail

PY="$1"
BASE="$2"
PRODUCT="$3"
TOOL="$4"
READY="$5"
PORTS="$6"
SNIPPET_A="$7"
SNIPPET_B="$8"
ENV="$(tr 'a-z-' 'A-Z_' <<< "$PRODUCT")"
WORK="$(mktemp -d)"
pids=()
cleanup() {
  for p in "${pids[@]}"; do kill -9 "$p" 2> /dev/null || true; done
  rm -rf "$WORK"
}
trap cleanup EXIT

fail() {
  echo "FAIL $*" >&2
  exit 1
}
ok() { echo "ok   $*"; }
lease() { "$TOOL" "$@"; }
# is_ready <n>: holder n's lease is up, by `ready` and by the ready tool, which
# have to agree; is_down <n>: it is not, by either.
is_ready() {
  lease ready --runtime "$WORK/rt$1" || fail "ready: $1's lease is not up"
  "$READY" "$WORK/rt$1" || fail "lease-ready: $1's lease is not up, though ready says it is"
}
is_down() {
  ! lease ready --runtime "$WORK/rt$1" || fail "ready: $1's lease is up"
  ! "$READY" "$WORK/rt$1" || fail "lease-ready: $1's lease is up, though ready says it is not"
}

# hold <n> <args…>: start holder n in the background; its pid in pids.
hold() {
  local n="$1"
  shift
  mkdir -p "$WORK/rt$n"
  "$TOOL" hold --runtime "$WORK/rt$n" --id "stub/$n" --name stub --root "$WORK/root$n" "$@" \
    > "$WORK/hold$n.log" 2>&1 &
  pids+=("$!")
}
# up <runtime>: wait until the lease in <runtime> is ready.
up_at() {
  for _ in $(seq 100); do
    "$READY" "$1" && return 0
    sleep 0.1
  done
  return 1
}
up() { up_at "$WORK/rt$1" || { cat "$WORK/hold$1.log" >&2; fail "$1's lease never became ready"; }; }
ports_of() { echo "$WORK/rt$1/$PRODUCT/ports.json"; }
port_of() { jq -r ".${2:-web}" "$(ports_of "$1")"; }

run() {
  local mode="$1"
  echo "── $mode ──"
  pids=()

  # Twenty at once, one preferred port.
  printf 'listen 127.0.0.1:@WEB_PORT@; mail @MAIL_PORT@; # @STUB_ID@\n' > "$WORK/server.conf"
  for n in $(seq 1 20); do
    hold "$n" --render "$WORK/server.conf=$WORK/rt$n/$PRODUCT/server.conf" \
      "web/server=127.0.0.1:$BASE" "mail/mail-smtp=127.0.0.1:$((BASE + 200))"
  done
  for n in $(seq 1 20); do up "$n"; done
  for n in $(seq 1 20); do is_ready "$n"; done
  local webs mails
  webs="$(for n in $(seq 1 20); do port_of "$n"; done | sort -n)"
  mails="$(for n in $(seq 1 20); do port_of "$n" mail; done | sort -n)"
  [ "$(uniq <<< "$webs" | wc -l)" = 20 ] || fail "$mode: twenty holders share web ports: $(tr '\n' ' ' <<< "$webs")"
  [ "$(uniq <<< "$mails" | wc -l)" = 20 ] || fail "$mode: twenty holders share mail ports"
  [ "$(head -n1 <<< "$webs")" = "$BASE" ] || fail "$mode: nobody got the preferred port $BASE"
  [ "$(tail -n1 <<< "$webs")" -lt "$((BASE + 100))" ] || fail "$mode: a port beyond the span"
  ok "$mode: twenty holders at once on one preferred port get twenty ports, $BASE up"

  grep -qx "listen 127.0.0.1:$(port_of 7); mail $(port_of 7 mail); # stub/7" "$WORK/rt7/$PRODUCT/server.conf" \
    || fail "$mode: template not rendered: $(cat "$WORK/rt7/$PRODUCT/server.conf")"
  [ "$(jq -r .stub_id "$(ports_of 7)")" = stub/7 ] || fail "$mode: ports.json has no stub_id"
  [ "$(jq -r .preferred.web "$(ports_of 7)")" = "$BASE" ] || fail "$mode: no preferred port in ports.json"
  [ "$(jq -r .identity "$(ports_of 7)")" = true ] || fail "$mode: a rendered template is not recorded as carrying the id"
  ok "$mode: the template is rendered with every leased port and the id; ports.json records them"
  grep -qx "$PRODUCT: $PRODUCT-ports: leased server=127.0.0.1:$(port_of 7) mail-smtp=127.0.0.1:$(port_of 7 mail) (pid $(jq -r .pid "$(ports_of 7)"))" "$WORK/hold7.log" \
    || fail "$mode: the holder did not log its lease: $(cat "$WORK/hold7.log")"
  ok "$mode: the holder logs the ports it leased"

  # Who holds the preferred port.
  local first=""
  for n in $(seq 1 20); do [ "$(port_of "$n")" = "$BASE" ] && first="$n"; done
  lease who "$BASE" | jq -e ".stub_id == \"stub/$first\"" > /dev/null || fail "$mode: who $BASE: $(lease who "$BASE")"
  lease who "$BASE" | jq -e '.answering | startswith("nothing")' > /dev/null || fail "$mode: who without a server: $(lease who "$BASE")"
  [ "$(lease show --runtime "$WORK/rt$first" web)" = "$BASE" ] || fail "$mode: show web"
  ok "$mode: who names the holder of $BASE, and show prints its port"

  # The probe path: a server on the leased port answering the id.
  "$PY" -c 'import socket, sys
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen()
while True:
    c, _ = s.accept(); req = c.recv(4096).decode()
    ok = req.startswith("GET /__stub/id ")
    c.sendall(("HTTP/1.0 200 OK\r\n\r\n" + sys.argv[2] if ok else "HTTP/1.0 404 Not Found\r\n\r\n").encode()); c.close()' \
    "$(port_of 3)" "stub/3" &
  local server=$!
  for _ in $(seq 50); do (exec 3<> "/dev/tcp/127.0.0.1/$(port_of 3)") 2> /dev/null && break; sleep 0.1; done
  lease who "$(port_of 3)" | jq -e '.stub_id == "stub/3" and .answering == "stub/3"' > /dev/null \
    || fail "$mode: who with a server: $(lease who "$(port_of 3)")"
  kill -9 "$server"
  wait "$server" 2> /dev/null || true
  ok "$mode: who asks the leased port's server for its id at the probe path"

  # Strict on a held port: refused, naming the holder and the hints.
  local rc=0
  lease hold --runtime "$WORK/rtx" --id stub/x --name strict --root /x --strict \
    --hint "Pick other ports: STUB_OFFSET=<n>." --pin-hint "not shown" \
    "web/server=127.0.0.1:$BASE" > "$WORK/strict.log" 2>&1 || rc=$?
  [ "$rc" = 1 ] || fail "$mode: strict on a held port exits $rc"
  grep -q "^$PRODUCT: cannot start strict: already in use: server=127.0.0.1:$BASE" "$WORK/strict.log" \
    && grep -q "held by instance stub/$first" "$WORK/strict.log" \
    && grep -q "Another instance on the same ports" "$WORK/strict.log" \
    && grep -qx "  Pick other ports: STUB_OFFSET=<n>." "$WORK/strict.log" \
    && ! grep -q "not shown" "$WORK/strict.log" || fail "$mode: strict message: $(cat "$WORK/strict.log")"
  [ ! -e "$WORK/rtx/$PRODUCT/ports.json" ] || fail "$mode: a refused hold wrote ports.json"
  ok "$mode: strict refuses a held port, naming the holder and the hints"

  # One holder per runtime: a second on a held one is refused, naming the
  # first, and leaves its ports.json alone.
  rc=0
  lease hold --runtime "$WORK/rt$first" --id stub/again --name again --root /again \
    "web/server=127.0.0.1:$((BASE + 300))" > "$WORK/again.log" 2>&1 || rc=$?
  [ "$rc" = 1 ] && grep -q "cannot start again: its ports are already leased by another $PRODUCT-ports (pid ${pids[$((first - 1))]})" "$WORK/again.log" \
    || fail "$mode: a second holder on one runtime: $rc $(cat "$WORK/again.log")"
  [ "$(jq -r .stub_id "$(ports_of "$first")")" = "stub/$first" ] || fail "$mode: a refused holder touched ports.json"
  is_ready "$first"
  ok "$mode: a second holder on a runtime already held is refused, and the first's lease stands"

  # SIGKILL frees the port: no stale claim, and ready no longer passes.
  local victim="${pids[$((first - 1))]}"
  kill -9 "$victim"
  wait "$victim" 2> /dev/null || true
  [ -e "$(ports_of "$first")" ] || fail "$mode: SIGKILL somehow removed ports.json"
  is_down "$first"
  rc=0
  lease show --runtime "$WORK/rt$first" web > /dev/null 2>&1 || rc=$?
  [ "$rc" = 3 ] || fail "$mode: show trusts a killed holder's ports.json (exit $rc)"
  # The next holder on that runtime drops the stale file and writes its own.
  hold "$first" --strict "web/server=127.0.0.1:$BASE"
  up "$first"
  is_ready "$first"
  [ "$(jq -r .pid "$(ports_of "$first")")" = "${pids[-1]}" ] || fail "$mode: the new holder kept a killed one's ports.json"
  [ "$(jq -r .web "$(ports_of "$first")")" = "$BASE" ] || fail "$mode: the new holder did not reclaim $BASE"
  kill -9 "${pids[-1]}"
  wait "${pids[-1]}" 2> /dev/null || true
  is_down "$first"
  hold k --strict "web/server=127.0.0.1:$BASE"
  up k
  [ "$(port_of k)" = "$BASE" ] || fail "$mode: the port a killed holder had is not free"
  [ "$(jq -r .identity "$(ports_of k)")" = false ] || fail "$mode: nothing rendered, yet ports.json claims the identity"
  ok "$mode: kill -9 frees the port at once; a killed holder's ports.json is stale, and the next holder reclaims it"

  # SIGHUP is outlived; SIGTERM: ports.json goes with the holder, and show then
  # exits 3 with the preferred ports.
  local last="${pids[-1]}"
  kill -HUP "$last"
  sleep 0.3
  lease ready --runtime "$WORK/rtk" || fail "$mode: a holder does not outlive SIGHUP"
  kill -TERM "$last"
  wait "$last" 2> /dev/null || true
  [ ! -e "$(ports_of k)" ] || fail "$mode: SIGTERM left ports.json"
  grep -q "$PRODUCT-ports: SIGTERM, releasing the leases" "$WORK/holdk.log" || fail "$mode: SIGTERM not logged"
  is_down k
  rc=0
  lease show --runtime "$WORK/rtk" --preferred "web=$BASE" web > "$WORK/show.out" 2> /dev/null || rc=$?
  [ "$rc" = 3 ] && [ "$(cat "$WORK/show.out")" = "$BASE" ] || fail "$mode: show on a lease that is down: $rc $(cat "$WORK/show.out")"
  ok "$mode: SIGHUP is outlived; SIGTERM removes ports.json, and show then exits 3 with the preferred port"

  for p in "${pids[@]}"; do kill -TERM "$p" 2> /dev/null || true; done
  for p in "${pids[@]}"; do wait "$p" 2> /dev/null || true; done
  pids=()

  # Something outside the product on the preferred port: moved past; strict names it.
  "$PY" -c 'import socket, sys, time
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
s.bind(("127.0.0.1", int(sys.argv[1]))); s.listen(); time.sleep(600)' "$BASE" &
  pids+=("$!")
  for _ in $(seq 50); do (exec 3<> "/dev/tcp/127.0.0.1/$BASE") 2> /dev/null && break; sleep 0.1; done
  hold o "web/server=127.0.0.1:$BASE"
  up o
  [ "$(port_of o)" != "$BASE" ] || fail "$mode: leased a port a plain listener has"
  [ "$(jq -r .moved.web "$(ports_of o)")" = "$BASE" ] || fail "$mode: moved not recorded"
  grep -q "server moved to 127.0.0.1:$(port_of o) ($BASE is in use by a process outside $PRODUCT)" "$WORK/holdo.log" \
    || fail "$mode: no move message: $(cat "$WORK/holdo.log")"
  rc=0
  lease hold --runtime "$WORK/rty" --id stub/y --name strict --root /y --strict \
    "web/server=127.0.0.1:$BASE" > "$WORK/strict2.log" 2>&1 || rc=$?
  [ "$rc" = 1 ] && grep -q "is in use by a process outside $PRODUCT" "$WORK/strict2.log" || fail "$mode: strict vs a plain listener: $(cat "$WORK/strict2.log")"
  grep -q "in use by a process outside $PRODUCT" <(lease who "$BASE") || fail "$mode: who on a plain listener"
  ok "$mode: a port held outside the product is moved past, and named as such by strict and who"

  # --dry-run holds nothing, not even the runtime's lock; --pin makes one port
  # strict and adds the pin hints.
  lease hold --runtime "$WORK/rtd" --id stub/d --name dry --root /d --dry-run "web=127.0.0.1:$((BASE + 50))"
  [ ! -e "$WORK/rtd/$PRODUCT/ports.json" ] && [ ! -e "$WORK/rtd/$PRODUCT/ports.lock" ] \
    && [ "$(lease who "$((BASE + 50))")" = "$((BASE + 50)): free" ] || fail "$mode: --dry-run held something"
  # The check never makes the lock file it tests, and a ports.json with no
  # holder is not a lease.
  mkdir -p "$WORK/rtd/$PRODUCT"
  echo '{"pid": 1, "web": 1}' > "$WORK/rtd/$PRODUCT/ports.json"
  is_down d
  [ ! -e "$WORK/rtd/$PRODUCT/ports.lock" ] || fail "$mode: lease-ready created ports.lock"
  rc=0
  lease hold --runtime "$WORK/rtp" --id stub/p --name pin --root /p --pin web \
    --pin-hint "The web port is pinned ($BASE)." --hint "Or pick an offset." \
    "web/server=127.0.0.1:$BASE" > "$WORK/pin.log" 2>&1 || rc=$?
  [ "$rc" = 1 ] && grep -qx "  The web port is pinned ($BASE)." "$WORK/pin.log" \
    && [ "$(grep -A1 "pinned" "$WORK/pin.log" | tail -n1)" = "  Or pick an offset." ] || fail "$mode: --pin web: $(cat "$WORK/pin.log")"
  ok "$mode: --dry-run holds nothing; --pin refuses rather than moving, with the pin hints first"

  for p in "${pids[@]}"; do kill -9 "$p" 2> /dev/null || true; done
  for p in "${pids[@]}"; do wait "$p" 2> /dev/null || true; done
  pids=()

  # The holder snippet lib.portLease.mk builds, from two shells at once, on
  # one preferred port: two ports, and the command reads each back.
  (
    cd "$WORK"
    rm -rf snippet-a snippet-b
    env "$STRICT_ENV=0" bash -c "$(cat "$SNIPPET_A")" > snippet-a.log 2>&1 &
    echo $! > snippet-a.pid
    env "$STRICT_ENV=0" bash -c "$(cat "$SNIPPET_B")" > snippet-b.log 2>&1 &
    echo $! > snippet-b.pid
  ) || true
  pids+=("$(cat "$WORK/snippet-a.pid")" "$(cat "$WORK/snippet-b.pid")")
  up_at "$WORK/snippet-a" && up_at "$WORK/snippet-b" \
    || fail "$mode: the snippets' leases are not up: $(cat "$WORK"/snippet-*.log)"
  local a b
  a="$(jq -r .web "$WORK/snippet-a/$PRODUCT/ports.json")"
  b="$(jq -r .web "$WORK/snippet-b/$PRODUCT/ports.json")"
  [ "$a" != "$b" ] && [ "$((a < b ? a : b))" = "$((BASE + 400))" ] || fail "$mode: two shells leased $a and $b"
  [ "$(cd "$WORK" && "$PORTS" web)" = "$a" ] || fail "$mode: $PRODUCT-ports web is not snippet-a's port"
  ok "$mode: lib.portLease.mk's holder, from two shells at once, leases two ports ($a, $b); $PRODUCT-ports reads them"
  for p in "${pids[@]}"; do kill -TERM "$p" 2> /dev/null || true; done
  for p in "${pids[@]}"; do wait "$p" 2> /dev/null || true; done
  pids=()
  # Strict by default: the second shell is refused while the first holds.
  (cd "$WORK" && bash -c "$(cat "$SNIPPET_A")" > snippet-a.log 2>&1) &
  pids+=("$!")
  up_at "$WORK/snippet-a" || fail "$mode: snippet-a alone: $(cat "$WORK/snippet-a.log")"
  rc=0
  (cd "$WORK" && bash -c "$(cat "$SNIPPET_B")") > "$WORK/snippet-b.log" 2>&1 || rc=$?
  [ "$rc" = 1 ] && grep -q "already in use: web=127.0.0.1:$((BASE + 400))" "$WORK/snippet-b.log" \
    || fail "$mode: a strict second shell: $rc $(cat "$WORK/snippet-b.log")"
  ok "$mode: strict by default, the second shell is refused while the first holds"
  (cd "$WORK" && "$PORTS" who "$((BASE + 400))") | jq -e '.stub_id == "stub/a"' > /dev/null || fail "$mode: $PRODUCT-ports who"
  (cd "$WORK" && "$PORTS" --path) | grep -qx "snippet-a/$PRODUCT/ports.json" || fail "$mode: $PRODUCT-ports --path"
  ok "$mode: $PRODUCT-ports who and --path"

  for p in "${pids[@]}"; do kill -9 "$p" 2> /dev/null || true; done
  for p in "${pids[@]}"; do wait "$p" 2> /dev/null || true; done
  pids=()
  rm -rf "$WORK"/rt* "$WORK"/*.log "$WORK"/snippet-*
}

# Isolated: decoys of the tool's imports that exit 97, on PYTHONPATH, are not
# found. The control shows they would be without -I.
decoy="$WORK/decoy"
mkdir -p "$decoy"
for m in argparse dataclasses json selectors socket typing port_lease; do
  echo 'raise SystemExit(97)' > "$decoy/$m.py"
done
rc=0
PYTHONPATH="$decoy" "$PY" -c 'import json' || rc=$?
[ "$rc" = 97 ] || fail "isolation: control: without -I, the decoys on PYTHONPATH were not imported (exit $rc)"
rc=0
(cd "$decoy" && PYTHONPATH="$decoy" "$TOOL" ready --runtime "$WORK/none") || rc=$?
[ "$rc" = 1 ] || fail "isolation: $PRODUCT-port-lease imported the decoys (exit $rc, not 1: not up)"
ok "isolated: the tool searches neither PYTHONPATH nor the working directory"

STRICT_ENV="${ENV}_STRICT_PORTS"
if [ "$(uname -s)" = Linux ]; then
  export "${ENV}_PORT_LEASE_BACKEND=abstract"
  run abstract
fi
export "${ENV}_PORT_LEASE_DIR=$WORK/locks"
export "${ENV}_PORT_LEASE_BACKEND=flock"
run flock
