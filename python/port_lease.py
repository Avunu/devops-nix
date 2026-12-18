"""Lease a development shell's TCP ports for as long as its processes run.

Each port a development shell evaluates is where a walk starts, not the port
itself: devenv's port allocator is the identity under its flake integration, so
a port fixed at evaluation stays taken when another checkout holds it. Two
checkouts of one project hash to the same ports, and on a CI host that runs
several jobs at once they collide.

Product-independent and standard library only. The product's name, what its
messages call one running copy (`noun`), the key its id is recorded under
(`id_field`), its holder process's name (`holder`) and the HTTP path its web
server answers its id on (`probe_path`) are arguments to main(), which
lib.portLease bakes into `<product>-port-lease`.

`hold` runs as the shell's first process (`<product>-ports`) and for each port
walks from the preferred one to preferred + span - 1:

  1. Claim it host-wide. On Linux that is a listening unix socket in the
     abstract namespace, `@<product>/port/<port>`: it lives in the network
     namespace, so every checkout on the host shares it, the systemd sandboxes
     of CI runners included (DynamicUser, PrivateTmp and ProtectHome leave them
     no directory in common, but the same loopback). EADDRINUSE means another
     holder has the port. The kernel drops the claim when this process exits,
     however it exits, so nothing is ever left stale. Elsewhere (darwin) it is
     an flock on /tmp/<product>-ports/<port>.lock, which ends the same way.
  2. Check that nothing else has it: a TCP bind with SO_REUSEADDR (nginx and Go
     set it too, so TIME_WAIT is no obstacle).
  3. Keep the claim for as long as the shell's processes run, and answer on it:
     a connect to the claim socket reads one JSON line naming the holder
     (`who`), which nothing else can say across those sandboxes.

Before any of that it takes an exclusive flock on <runtime>/<product>/ports.lock
and keeps it for as long as it runs, and drops a ports.json a holder that was
killed left behind. Then it renders the templates it was given (@<KEY>_PORT@
for each leased key, @<ID_FIELD>@ for the id), writes
<runtime>/<product>/ports.json in one rename, and waits. The processes that bind
the ports start after it and read them from that file.

The lease is up when ports.json is there and ports.lock is held (`ready`). That
check is a file test and a non-blocking flock, which `<product>-lease-ready`
does without Python for the probes that poll it.

Run isolated (`python3 -I`, lib.python.command): a script directly in
/nix/store would otherwise have Python list all of /nix/store for its imports.

With --strict (or --pin KEY for one port) only the preferred port is tried, and
a taken one is refused with the holder named and the product's --hint lines.

    hold --runtime DIR --id ID --name NAME --root PATH [--strict] [--pin KEY]
         [--span N] [--hint TEXT]... [--pin-hint TEXT]...
         [--render TEMPLATE=OUT]... [--dry-run] KEY[/LABEL]=HOST:PORT...
    ready --runtime DIR
    show --runtime DIR [--preferred KEY=PORT]... [--json | KEY]
    who PORT [--host HOST]

`show` exits 3 when the lease is not up, after printing the preferred ports.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import json
import os
import selectors
import signal
import socket
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The walk's length: devenv's own allocator tries as many (MAX_ATTEMPTS).
SPAN = 100

#: Not running: `show`'s exit status.
NOT_UP = 3

#: How long `hold` retries the runtime's lock: a `ready` that is testing it
#: holds a shared lock for a moment.
LOCK_WAIT = 10.0

#: ports.json's own keys, which no port key or id field may shadow.
RESERVED = ("name", "root", "pid", "runtime", "preferred", "moved", "identity")


@dataclass(frozen=True)
class Product:
    name: str
    noun: str
    id_field: str
    holder: str
    probe_path: str | None

    @property
    def env(self) -> str:
        return self.name.upper().replace("-", "_")

    def say(self, msg: str) -> None:
        print(f"{self.name}: {msg}", file=sys.stderr, flush=True)

    def backend(self) -> str:
        """abstract (Linux) or flock. <P>_PORT_LEASE_BACKEND=flock forces the
        second, so its tests run on Linux too."""
        forced = os.environ.get(f"{self.env}_PORT_LEASE_BACKEND", "")
        if forced in ("abstract", "flock"):
            return forced
        return "abstract" if sys.platform.startswith("linux") else "flock"

    def claim_name(self, port: int) -> str:
        # The port alone, not host:port: two holders on one port collide
        # whatever loopback address each binds.
        return f"\0{self.name}/port/{port}"

    def lock_dir(self) -> Path:
        return Path(
            os.environ.get(f"{self.env}_PORT_LEASE_DIR") or f"/tmp/{self.name}-ports"
        )

    def dir(self, runtime: str) -> Path:
        return Path(runtime) / self.name

    def ports_file(self, runtime: str) -> Path:
        return self.dir(runtime) / "ports.json"

    def lock_file(self, runtime: str) -> Path:
        """Held (an exclusive flock) by the holder for as long as it runs.
        Never removed: a reader that opened a removed one would lock a file
        nobody else can see."""
        return self.dir(runtime) / "ports.lock"


class Claim:
    """One port, claimed host-wide until release() or this process ends."""

    def __init__(
        self, port: int, sock: socket.socket | None = None, fd: int | None = None
    ) -> None:
        self.port = port
        self.sock = sock
        self.fd = fd

    def release(self) -> None:
        if self.sock is not None:
            self.sock.close()
            self.sock = None
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def claim(p: Product, port: int, identity: dict[str, Any]) -> Claim | None:
    """The claim on PORT, or None when another holder has it."""
    if p.backend() == "abstract":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            sock.bind(p.claim_name(port))
        except OSError as e:
            sock.close()
            if e.errno == errno.EADDRINUSE:
                return None
            raise
        sock.listen(16)
        sock.setblocking(False)
        return Claim(port, sock=sock)
    d = p.lock_dir()
    d.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        d.chmod(0o1777)
    fd = os.open(d / f"{port}.lock", os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o666)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    with contextlib.suppress(OSError):
        os.fchmod(fd, 0o666)
    os.ftruncate(fd, 0)
    os.pwrite(fd, (json.dumps(identity) + "\n").encode(), 0)
    return Claim(port, fd=fd)


def holder(p: Product, port: int) -> dict[str, Any] | None:
    """The identity of the holder of PORT's claim, or None when none has it."""
    if p.backend() == "abstract":
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(2)
        try:
            sock.connect(p.claim_name(port))
            data = b""
            while b"\n" not in data:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                data += chunk
        except OSError:
            return None
        finally:
            sock.close()
        try:
            value = json.loads(data.decode() or "null")
        except ValueError:
            return {}
        return value if isinstance(value, dict) else {}
    path = p.lock_dir() / f"{port}.lock"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            text = os.pread(fd, 65536, 0).decode(errors="replace")
            try:
                value = json.loads(text)
            except ValueError:
                return {}
            return value if isinstance(value, dict) else {}
        return None
    finally:
        os.close(fd)


def tcp_free(host: str, port: int) -> bool:
    """Nothing has HOST:PORT bound. SO_REUSEADDR, as nginx and Go bind it, so a
    port with only TIME_WAIT connections left counts as free."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError:
        return False
    family, _, _, _, addr = infos[0]
    sock = socket.socket(family, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(addr)
    except OSError:
        return False
    finally:
        sock.close()
    return True


def outside(p: Product) -> str:
    return f"in use by a process outside {p.name}"


def describe(p: Product, port: int, host: str = "127.0.0.1") -> str:
    """Who has PORT, for a message."""
    who = holder(p, port)
    if who is not None:
        return f"held by {p.noun} {who.get(p.id_field, '?')} (pid {who.get('pid', '?')}, {who.get('root', '?')})"
    if not tcp_free(host, port):
        return outside(p)
    return "free"


@dataclass(frozen=True)
class Want:
    key: str
    label: str
    host: str
    port: int


def parse_want(text: str) -> Want:
    """KEY[/LABEL]=HOST:PORT."""
    name, sep, addr = text.partition("=")
    host, colon, port = addr.rpartition(":")
    if not (sep and colon and host and port.isdigit() and name):
        raise argparse.ArgumentTypeError(f"not KEY[/LABEL]=HOST:PORT: {text!r}")
    key, _, label = name.partition("/")
    return Want(key, label or key, host, int(port))


def lock_runtime(p: Product, runtime: str, wait: float = LOCK_WAIT) -> int | None:
    """The runtime's lock, taken exclusively: its fd, kept open (and so held)
    until this process ends. None when another holder of this runtime has it."""
    path = p.lock_file(runtime)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    deadline = time.monotonic() + wait
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= deadline:
                os.close(fd)
                return None
            time.sleep(0.05)


def lock_held(p: Product, runtime: str) -> bool:
    """Some process holds the runtime's lock: a `hold` that is running. A shared
    lock taken here is refused while it does, and dropped at once otherwise."""
    try:
        fd = os.open(p.lock_file(runtime), os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    except OSError:
        return False
    finally:
        os.close(fd)
    return False


def write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}")
    tmp.write_text(text)
    os.replace(tmp, path)


def alive(pid: Any) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def live(p: Product, runtime: str) -> dict[str, Any] | None:
    """ports.json, when the holder that wrote it is still running: the
    runtime's lock is held, which no holder that was killed still does, and a
    holder drops a file its killed predecessor left before it writes its own."""
    try:
        data = json.loads(p.ports_file(runtime).read_text())
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or not alive(data.get("pid"))
        or not lock_held(p, runtime)
    ):
        return None
    return data


def serve(
    p: Product, runtime: str, claims: list[Claim], identity: dict[str, Any]
) -> int:
    """Answer on the claims until a signal ends the holder; then drop ports.json."""
    line = (json.dumps(identity) + "\n").encode()

    def stop(signum: int, _frame: Any) -> None:
        # Said, so a lease that ends early can be traced in the process's log.
        p.say(f"{p.holder}: {signal.Signals(signum).name}, releasing the leases")
        raise SystemExit(0)

    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, stop)
    # Like nginx and the database servers, outlive a hangup: the manager stops
    # the processes with SIGTERM, and a lease that ended under a running server
    # would let another checkout take its port.
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    sel = selectors.DefaultSelector()
    try:
        for c in claims:
            if c.sock is not None:
                sel.register(c.sock, selectors.EVENT_READ)
        while True:
            if not sel.get_map():
                signal.pause()
                continue
            for key, _ in sel.select():
                sock = key.fileobj
                assert isinstance(sock, socket.socket)
                try:
                    conn, _ = sock.accept()
                except OSError:
                    continue
                with contextlib.suppress(OSError):
                    conn.settimeout(1)
                    conn.sendall(line)
                conn.close()
    finally:
        path = p.ports_file(runtime)
        with contextlib.suppress(OSError, ValueError, AttributeError):
            if json.loads(path.read_text()).get("pid") == os.getpid():
                path.unlink()
        for c in claims:
            c.release()


def hold(p: Product, args: argparse.Namespace) -> int:
    identity = {
        p.id_field: args.id,
        "name": args.name,
        "root": args.root,
        "pid": os.getpid(),
    }
    if not args.dry_run:
        # One holder per runtime, and the lock `ready` tests: kept until exit.
        if lock_runtime(p, args.runtime) is None:
            other = ""
            with contextlib.suppress(OSError, ValueError, AttributeError):
                other = f" (pid {json.loads(p.ports_file(args.runtime).read_text()).get('pid', '?')})"
            p.say(
                f"cannot start {args.name}: its ports are already leased by another {p.holder}{other}"
            )
            return 1
        # Whatever is here, a holder that was killed wrote: drop it before the
        # lock makes it look live.
        with contextlib.suppress(FileNotFoundError):
            p.ports_file(args.runtime).unlink()
    pinned = set(args.pin)
    claims: list[Claim] = []
    got: dict[str, int] = {}
    moved: dict[str, int] = {}
    taken: list[tuple[Want, str]] = []
    for want in args.want:
        strict = args.strict or want.key in pinned
        last = want.port if strict else min(want.port + args.span - 1, 65535)
        first_holder = ""
        for port in range(want.port, last + 1):
            if port in got.values():
                continue
            reason = ""
            c = claim(p, port, identity)
            if c is not None and not tcp_free(want.host, port):
                c.release()
                c = None
                reason = outside(p)
            elif c is None:
                reason = describe(p, port, want.host)
            if c is None:
                first_holder = first_holder or reason
                continue
            claims.append(c)
            got[want.key] = port
            if port != want.port:
                moved[want.key] = want.port
                if not args.dry_run:
                    p.say(
                        f"{want.label} moved to {want.host}:{port} ({want.port} is {first_holder})"
                    )
            break
        else:
            taken.append((want, first_holder))

    if taken:
        for c in claims:
            c.release()
        refused = [(w, r) for w, r in taken if args.strict or w.key in pinned]
        if refused:
            listing = " ".join(f"{w.label}={w.host}:{w.port}" for w, _ in refused)
            p.say(f"cannot start {args.name}: already in use: {listing}")
            for w, reason in refused:
                print(f"  {w.label}={w.host}:{w.port} is {reason}.", file=sys.stderr)
            print(
                f"  Another {p.noun} on the same ports, or this {p.noun} already up in another shell.",
                file=sys.stderr,
            )
            hints = list(args.hint)
            if any(w.key in pinned for w, _ in refused):
                hints = list(args.pin_hint) + hints
            for text in hints:
                print(f"  {text}", file=sys.stderr)
        for w, reason in taken:
            if (w, reason) not in refused:
                p.say(
                    f"cannot start {args.name}: no free port for {w.label} in {w.port}-"
                    f"{min(w.port + args.span - 1, 65535)} (the first is {reason})"
                )
        return 1

    if args.dry_run:
        for c in claims:
            c.release()
        return 0

    lease_dir = p.dir(args.runtime)
    id_token = f"@{p.id_field.upper()}@"
    for spec in args.render:
        template, _, out = spec.partition("=")
        text = Path(template).read_text().replace(id_token, args.id)
        for key, port in got.items():
            text = text.replace(f"@{key.upper()}_PORT@", str(port))
        write_atomic(Path(out) if out else lease_dir / Path(template).name, text)
    record = {
        **identity,
        "runtime": args.runtime,
        **got,
        "preferred": {w.key: w.port for w in args.want},
        "moved": moved,
        # Whether something serves the id: only a rendered file carries it.
        "identity": bool(args.render),
    }
    write_atomic(p.ports_file(args.runtime), json.dumps(record, indent=2) + "\n")
    # One line when the lease is up, so a start that failed shows in the
    # holder's log whether it got this far.
    p.say(
        f"{p.holder}: leased {' '.join(f'{w.label}={w.host}:{got[w.key]}' for w in args.want)} (pid {os.getpid()})"
    )
    return serve(p, args.runtime, claims, identity)


def ready(p: Product, args: argparse.Namespace) -> int:
    """ports.json is there and the runtime's lock is held: a file left by a
    holder that was killed never counts. `<product>-lease-ready` is this check
    without Python, for the probes and waits that poll it."""
    try:
        data = json.loads(p.ports_file(args.runtime).read_text())
    except (OSError, ValueError):
        return 1
    return 0 if isinstance(data, dict) and lock_held(p, args.runtime) else 1


def show(p: Product, args: argparse.Namespace) -> int:
    data = live(p, args.runtime)
    preferred = dict(item.split("=", 1) for item in args.preferred)
    if data is None:
        p.say(
            f"the {p.noun} is not up; these are the preferred ports, leased at devenv up"
        )
        if args.key:
            value = preferred.get(args.key)
            if value is not None:
                print(value)
        elif args.json:
            print(json.dumps({k: int(v) for k, v in preferred.items()}, indent=2))
        else:
            for k, v in preferred.items():
                print(f"{k} {v}")
        return NOT_UP
    if args.json:
        print(json.dumps(data, indent=2))
    elif args.key:
        if args.key not in data:
            return 1
        value = data[args.key]
        print(value if isinstance(value, str) else json.dumps(value))
    else:
        print(f"{p.id_field} {data.get(p.id_field, '?')}")
        for k in data.get("preferred", {}):
            note = (
                f" (moved from {data['moved'][k]})"
                if k in data.get("moved", {})
                else ""
            )
            print(f"{k} {data[k]}{note}")
    return 0


def answering(p: Product, host: str, port: int) -> str:
    """Which id the web server on HOST:PORT answers at the product's probe
    path: the claim names who leased the port, this who serves on it, and the
    two differ when something else bound it meanwhile."""
    assert p.probe_path is not None
    try:
        with socket.create_connection((host, port), timeout=2) as sock:
            sock.sendall(
                f"GET {p.probe_path} HTTP/1.0\r\nHost: {host}:{port}\r\n\r\n".encode()
            )
            data = b""
            while chunk := sock.recv(4096):
                data += chunk
    except OSError as e:
        return f"nothing ({e.strerror or e})"
    head, _, body = data.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode(errors="replace")
    return (
        body.decode(errors="replace").strip()
        if " 200 " in status
        else f"not a {p.noun} ({status})"
    )


def who(p: Product, args: argparse.Namespace) -> int:
    found = holder(p, args.port)
    if found is not None:
        if p.probe_path is not None:
            found = {**found, "answering": answering(p, args.host, args.port)}
        print(json.dumps(found))
    elif not tcp_free(args.host, args.port):
        print(f"{args.port}: {outside(p)}")
    else:
        print(f"{args.port}: free")
    return 0


def main(
    argv: list[str] | None = None,
    *,
    product: str,
    noun: str = "project",
    id_field: str = "id",
    holder: str | None = None,
    probe_path: str | None = None,
    prog: str | None = None,
) -> int:
    p = Product(product, noun, id_field, holder or f"{product}-ports", probe_path)
    ap = argparse.ArgumentParser(
        prog=prog or f"{product}-port-lease",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    h = sub.add_parser(
        "hold", help=f"lease the ports and keep them while the {noun} runs"
    )
    h.add_argument("--runtime", required=True)
    h.add_argument("--id", required=True)
    h.add_argument("--name", required=True)
    h.add_argument("--root", required=True)
    h.add_argument("--strict", action="store_true", help="try only each preferred port")
    h.add_argument(
        "--pin",
        action="append",
        default=[],
        metavar="KEY",
        help="try only KEY's preferred port",
    )
    h.add_argument("--span", type=int, default=SPAN)
    h.add_argument(
        "--hint",
        action="append",
        default=[],
        metavar="TEXT",
        help="a line for a strict refusal",
    )
    h.add_argument(
        "--pin-hint",
        action="append",
        default=[],
        metavar="TEXT",
        help="a line for a pinned port's refusal",
    )
    h.add_argument("--render", action="append", default=[], metavar="TEMPLATE=OUT")
    h.add_argument(
        "--dry-run", action="store_true", help="check, report a refusal, hold nothing"
    )
    h.add_argument("want", nargs="+", type=parse_want, metavar="KEY[/LABEL]=HOST:PORT")

    r = sub.add_parser("ready", help="exit 0 when the lease is up")
    r.add_argument("--runtime", required=True)

    s = sub.add_parser("show", help="print the leased ports (exit 3: not up)")
    s.add_argument("--runtime", required=True)
    s.add_argument("--preferred", action="append", default=[], metavar="KEY=PORT")
    s.add_argument("--json", action="store_true")
    s.add_argument("key", nargs="?")

    w = sub.add_parser("who", help="which holder has a port")
    w.add_argument("port", type=int)
    w.add_argument("--host", default="127.0.0.1")

    args = ap.parse_args(argv)
    if args.cmd == "hold":
        if args.span < 1:
            ap.error("--span must be at least 1")
        keys = [want.key for want in args.want]
        clash = sorted(
            {k for k in keys if keys.count(k) > 1 or k in RESERVED or k == id_field}
        )
        if clash:
            ap.error(f"port keys repeated or reserved: {' '.join(clash)}")
    return {"hold": hold, "ready": ready, "show": show, "who": who}[args.cmd](p, args)
