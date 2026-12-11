"""pnpm-lock.yaml's yarn 1 twin: a yarn.lock beside a pnpm lock, derived from it
(docs/conventions.md, JavaScript).

Product-independent and standard library only (written to 3.11). The
conversion is lockgraph's, run by lib/node/lockgraph-convert.mjs with the
pinned lockgraph (lib/node/lockgraph.nix). This module cleans what yarn 1 cannot
write (the root entry lockgraph adds, the peer suffixes of dependency values),
gates the result against the pnpm lock and package.json, and stamps the marker
that ties the yarn.lock to the pnpm lock's bytes. python/node.py reads that
marker to decide which lock a folder installs with.

    convert DIR   write DIR/yarn.lock from DIR/pnpm-lock.yaml
    check DIR     pass when DIR/yarn.lock is the conversion of the current
                  pnpm-lock.yaml; otherwise print the problems
    --verify-install  (with either) also run yarn 1's frozen install of
                  package.json and yarn.lock in a temporary folder

Exit codes: 0 done, or the check passed. 1 the check failed: a problem with the
yarn.lock, the gate, or lockgraph's conversion (one line each on stderr).
2 usage, or a refusal: DIR has no package.json or pnpm-lock.yaml, the lock is
not lockfileVersion 9.0, package.json names pnpm in `packageManager` (yarn 1
refuses that beside a yarn.lock), or a tool is not configured.

Environment, set by lib.node.pnpmToYarn's wrapper:
    PNPM_TO_YARN_NODE       node (default: node)
    PNPM_TO_YARN_HELPER     lib/node/lockgraph-convert.mjs
    PNPM_TO_YARN_LOCKGRAPH  lockgraph's dist/index.js
    PNPM_TO_YARN_YARN       yarn 1, for --verify-install (default: yarn)

Yarn 1 cannot keep peer variants, so the peer suffix is dropped and every
dependency value in the yarn.lock is an exact version; the patterns keep the
ranges package.json and the packages state. The gate checks that every pnpm
package is present, under its one version. A package whose peer variants
depend on different things is refused rather than converted: one yarn entry
would keep one variant's dependencies and lose the others'.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

PNPM_LOCK = "pnpm-lock.yaml"
YARN_LOCK = "yarn.lock"
HEADER = "# yarn lockfile v1"
ROOT_PATTERN = ".@0.0.0"
DEP_BLOCKS = ("dependencies", "optionalDependencies")
PACKAGE_SECTIONS = ("dependencies", "devDependencies", "optionalDependencies")

_MARKER = re.compile(
    r"^# derived-from: pnpm-lock\.yaml sha256=([0-9a-f]{64})$", re.MULTILINE
)
# A quoted string (JSON, as yarn writes it) or a run of bare characters.
_TOKEN = re.compile(r'"(?:[^"\\]|\\.)*"|[^\s"]+')
# A block header's patterns: the same, with commas between them.
_PATTERN = re.compile(r'"(?:[^"\\]|\\.)*"|[^,\s"]+')


class Refusal(Exception):
    """A folder this cannot convert, or a tool it is not set up with. Exit 2."""


class ConvertError(Exception):
    """The conversion or the gate failed: one problem per line. Exit 1."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("\n".join(problems))
        self.problems = list(problems)


@dataclass
class Entry:
    """One yarn.lock block: its patterns (as the header writes them), its
    version, and the specs of its dependencies and optionalDependencies."""

    patterns: tuple[str, ...]
    version: str = ""
    deps: dict[str, str] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return package_of(self.patterns[0])


# ── pnpm ───────────────────────────────────────────────────────────────────


def project_lines(text: str) -> list[str]:
    """The lock's last YAML document: pnpm 11+ puts an env document first."""
    lines = text.split("\n")
    marks = [i for i, line in enumerate(lines) if line == "---"]
    return lines[marks[-1] + 1 :] if marks else lines


def unquote(scalar: str) -> str:
    """A YAML scalar's text, without its quotes: pnpm writes single quotes, and
    a formatter may rewrite them double."""
    if len(scalar) >= 2 and scalar[0] == scalar[-1]:
        if scalar[0] == "'":
            return scalar[1:-1].replace("''", "'")
        if scalar[0] == '"':
            return json.loads(scalar)
    return scalar


def split_at_last_at(spec: str) -> tuple[str, str]:
    """`name@version` as (name, version): the last "@" that is not the first
    character, so a scope's "@" stays in the name."""
    i = spec.rfind("@")
    if i <= 0:
        raise ValueError(f"{spec!r} is not name@version")
    return spec[:i], spec[i + 1 :]


def strip_peers(spec: str) -> str:
    """spec without its trailing parenthesised peer suffix, nested ones
    included: `1.121.0(sass@1.108.2)` is `1.121.0`, and `1.0.0(a@1(b@2))` is
    `1.0.0`. A spec with unbalanced parentheses is returned as it is."""
    while spec.endswith(")"):
        depth = 0
        for i in range(len(spec) - 1, -1, -1):
            if spec[i] == ")":
                depth += 1
            elif spec[i] == "(":
                depth -= 1
                if depth == 0:
                    break
        else:
            return spec
        spec = spec[:i]
    return spec


def _refuse_explicit_key(line: str) -> None:
    """Refuse pnpm's explicit `? key` / `: value` entries, the form it writes for a
    long key. The readers here take one key per line, so they cannot read one."""
    if line.startswith(("  ? ", "  : ")):
        raise ValueError(
            "pnpm-lock.yaml has an explicit `? key` entry (pnpm writes one for a "
            "long key), which pnpm-to-yarn does not read"
        )


def pnpm_pairs(lock_text: str) -> set[tuple[str, str]]:
    """The (name, version) of every package in a pnpm v9 lock's packages section.

    Raises ValueError when the lock is not lockfileVersion 9.0."""
    lines = project_lines(lock_text)
    version = next(
        (
            unquote(line.split(":", 1)[1].strip())
            for line in lines
            if line.startswith("lockfileVersion:")
        ),
        None,
    )
    if version != "9.0":
        raise ValueError(
            f"pnpm-lock.yaml is lockfileVersion {version!r}; pnpm-to-yarn reads "
            "9.0 (pnpm 9 and later)"
        )
    pairs: set[tuple[str, str]] = set()
    inside = False
    for line in lines:
        if line == "packages:":
            inside = True
            continue
        if not inside:
            continue
        if line and not line.startswith(" "):
            break
        _refuse_explicit_key(line)
        m = re.fullmatch(r"  ([^ ].*):", line)
        if m:
            key = strip_peers(unquote(m.group(1)))
            pairs.add(split_at_last_at(key))
    return pairs


def snapshot_edges(
    lock_text: str,
) -> list[tuple[tuple[str, str], frozenset[tuple[str, str]]]]:
    """Each snapshot of a pnpm v9 lock, in order: its (name, version), peer
    suffix stripped, and its dependencies and optionalDependencies as the set of
    (name, spec) pairs, specs peer-stripped. A npm alias's spec is `target@version`
    as pnpm writes it. One package's peer variants are several snapshots."""
    snapshots: list[tuple[tuple[str, str], frozenset[tuple[str, str]]]] = []
    current: tuple[str, str] | None = None
    edges: set[tuple[str, str]] = set()
    block = ""
    inside = False
    for line in project_lines(lock_text):
        if line == "snapshots:":
            inside = True
            continue
        if not inside:
            continue
        if line and not line.startswith(" "):
            break
        _refuse_explicit_key(line)
        m = re.fullmatch(r"  ([^ ].*?):(?: \{\})?", line)
        if m:
            if current is not None:
                snapshots.append((current, frozenset(edges)))
            current = split_at_last_at(strip_peers(unquote(m.group(1))))
            edges = set()
            block = ""
            continue
        m = re.fullmatch(r"    ([^ ].*):", line)
        if m:
            block = m.group(1)
            continue
        m = re.fullmatch(r"      ([^ ].*?): (.*)", line)
        if m and current is not None and block in DEP_BLOCKS:
            name = unquote(m.group(1))
            edges.add((name, strip_peers(unquote(m.group(2).strip()))))
    if current is not None:
        snapshots.append((current, frozenset(edges)))
    return snapshots


def peer_variant_problems(lock_text: str) -> list[str]:
    """One problem per package whose peer variants (its snapshots with one name
    and version) depend on different things. A yarn 1 entry keeps one set of
    dependencies, so converting such a package drops the others' edges. Variants
    that depend on the same things are one entry, and pass."""
    variants: dict[tuple[str, str], set[frozenset[tuple[str, str]]]] = {}
    for pair, edges in snapshot_edges(lock_text):
        variants.setdefault(pair, set()).add(edges)
    return [
        f"{name}@{version} has {len(sets)} peer variants with different dependencies "
        "in pnpm-lock.yaml; yarn 1 keeps one set of them"
        for (name, version), sets in sorted(variants.items())
        if len(sets) > 1
    ]


def declares_pnpm(pj: Mapping[str, object]) -> bool:
    """Whether package.json's `packageManager` names pnpm (Corepack's
    "pnpm@9.15.0"). lib/node/default.nix's declaredManager reads it the same way;
    yarn 1 refuses that declaration beside a yarn.lock."""
    pm = pj.get("packageManager")
    if not isinstance(pm, str):
        return False
    m = re.fullmatch(r"([^@]+)@([^+]+).*", pm)
    return (m.group(1) if m else pm) == "pnpm"


PNPM_IN_PACKAGE_MANAGER = (
    "package.json names pnpm in packageManager, which yarn 1 refuses beside a "
    "derived yarn.lock; declare pnpm with devEngines.packageManager instead"
)


# ── yarn 1 ─────────────────────────────────────────────────────────────────


def split_pattern(pattern: str) -> tuple[str, str]:
    """`name@range` as (name, range), split at the first "@" after the first
    character. A range may hold an "@" of its own (`npm:bar@^1`)."""
    i = pattern.find("@", 1)
    if i < 0:
        return pattern, ""
    return pattern[:i], pattern[i + 1 :]


def package_of(pattern: str) -> str:
    """The package a yarn pattern installs: an alias (`foo@npm:bar@^1`) is bar."""
    name, rng = split_pattern(pattern)
    if rng.startswith("npm:"):
        name = split_pattern(rng[4:])[0]
    return name


def yarn_quote(text: str) -> str:
    """text as yarn 1 writes a key or a value: JSON-quoted unless it reads back
    bare (yarn's own rule, which reproduces every header in the lockfiles this
    was checked against)."""
    bare = (
        bool(re.match(r"[a-zA-Z]", text))
        and not re.search(r'[:\s\\",\[\]]', text)
        and not text.startswith(("true", "false"))
    )
    return text if bare else json.dumps(text, ensure_ascii=False)


def _unquote_token(token: str) -> str:
    return json.loads(token) if token.startswith('"') else token


def _is_header(line: str) -> bool:
    return bool(line) and not line[0].isspace() and not line.startswith("#")


def _header_patterns(line: str) -> list[str]:
    return [_unquote_token(t) for t in _PATTERN.findall(line.removesuffix(":"))]


def _dedupe(items: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(items))


def _strip_line(line: str) -> str:
    """A property or dependency line, with its peer suffixes stripped. Any other
    line is returned as it was."""
    if "(" not in line:
        return line

    def fix(m: re.Match[str]) -> str:
        token = m.group(0)
        if "(" not in token:
            return token
        return yarn_quote(strip_peers(_unquote_token(token)))

    return _TOKEN.sub(fix, line)


# A package name as yarn 1 keeps it: a scope's "@" and "/" are in it, a URL's ":"
# is not. npm_alias reads a spec's target with it.
_PACKAGE_NAME = re.compile(r"(?:@[^@/\s:]+/)?[^@/\s:]+")


def npm_alias(spec: str) -> str | None:
    """`target@version` when spec is a transitive npm alias as lockgraph writes
    it: the target's name and an exact version, with no `npm:` before them. pnpm
    writes a transitive alias so (`string-width-cjs: string-width@4.2.3`), and
    lockgraph keeps that form. None for any other spec, a URL or a range."""
    i = spec.rfind("@")
    if i <= 0 or not spec[i + 1 :][:1].isdigit():
        return None
    return spec if _PACKAGE_NAME.fullmatch(spec[:i]) else None


def _pattern(pattern: str) -> str:
    """A header pattern with its peer suffix stripped, and an alias written as
    yarn 1 writes it: `name@target@version` becomes `name@npm:target@version`."""
    spec = strip_peers(pattern)
    name, rng = split_pattern(spec)
    target = npm_alias(rng)
    return f"{name}@npm:{target}" if target else spec


def _dependency(line: str) -> str:
    """A dependency line (`name spec`) with its spec's peer suffix stripped, and
    an alias's spec written with yarn 1's `npm:`. Any other line is returned as
    it was, its quoting too."""
    tokens = _TOKEN.findall(line)
    if len(tokens) != 2:
        return _strip_line(line)
    raw = tokens[1]
    spec = _unquote_token(raw)
    fixed = strip_peers(spec)
    target = npm_alias(fixed)
    if target:
        fixed = f"npm:{target}"
    if fixed == spec:
        return line
    return line.rstrip()[: -len(raw)] + yarn_quote(fixed)


def cleanup(raw: str) -> str:
    """lockgraph's yarn text as yarn 1 writes it: the root entry (".@0.0.0")
    removed; peer suffixes stripped wherever they sit (a block's patterns, a
    dependency's spec), and a pattern that stripping makes a duplicate dropped;
    a transitive npm alias written with yarn 1's `npm:`. Everything else stays
    as it was, in order."""
    out: list[str] = []
    lines = raw.split("\n")
    block = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        i += 1
        if not _is_header(line):
            indent = len(line) - len(line.lstrip(" "))
            if indent == 2:
                text = line.strip()
                block = text[:-1] if text.endswith(":") else ""
            elif indent == 0:
                block = ""
            if indent == 4 and block in DEP_BLOCKS:
                out.append(_dependency(line))
            else:
                out.append(_strip_line(line))
            continue
        block = ""
        patterns = _header_patterns(line)
        if patterns == [ROOT_PATTERN]:
            while i < len(lines) and lines[i] != "":
                i += 1
            i += 1  # the blank line after the block
            continue
        fixed = [_pattern(p) for p in patterns]
        if fixed != patterns:
            line = ", ".join(yarn_quote(p) for p in _dedupe(fixed)) + ":"
        out.append(line)
    return "\n".join(out)


def parse_yarn(text: str) -> list[Entry]:
    """The blocks of a yarn 1 lock: each one's patterns, version, and the specs
    of its dependencies and optionalDependencies, as name to spec."""
    entries: list[Entry] = []
    current: Entry | None = None
    block = ""
    for line in text.split("\n"):
        if not line:
            block = ""
            continue
        if line.startswith("#"):
            continue
        if not line.startswith(" "):
            current = Entry(tuple(_header_patterns(line)))
            entries.append(current)
            block = ""
            continue
        if current is None:
            raise ValueError("yarn.lock has a property before any entry")
        indent = len(line) - len(line.lstrip(" "))
        tokens = [_unquote_token(t) for t in _TOKEN.findall(line.strip())]
        if indent == 2 and len(tokens) == 1 and tokens[0].endswith(":"):
            block = tokens[0][:-1]
        elif indent == 2:
            if tokens and tokens[0] == "version" and len(tokens) > 1:
                current.version = tokens[1]
            block = ""
        elif indent == 4 and block in DEP_BLOCKS and len(tokens) >= 2:
            current.deps[tokens[0]] = tokens[1]
    return entries


def gate(
    pnpm: set[tuple[str, str]],
    yarn_text: str,
    package_json: Mapping[str, object],
) -> list[str]:
    """Why yarn_text is not a faithful twin of the pnpm packages (name, version)
    pnpm and package_json describe, one string per problem; [] when it is.

    (a) the yarn (name, version) pairs are the pnpm ones, exactly;
    (b) every dependency spec of every entry has its entry, name@spec;
    (c) every package.json dependency has its entry, name@range;
    (d) no parenthesis is left in a pattern, a version or a spec;
    (e) no pattern names two entries."""
    entries = parse_yarn(yarn_text)
    problems: list[str] = []

    yarn_pairs = {(e.name, e.version) for e in entries}
    for name, version in sorted(pnpm - yarn_pairs):
        problems.append(f"missing from yarn.lock: {name}@{version}")
    for name, version in sorted(yarn_pairs - pnpm):
        problems.append(f"extra in yarn.lock: {name}@{version}")

    owner: dict[str, Entry] = {}
    for e in entries:
        for pattern in e.patterns:
            if owner.setdefault(pattern, e) is not e:
                problems.append(f"{pattern} names two entries in yarn.lock")

    for e in entries:
        for dep, spec in sorted(e.deps.items()):
            if f"{dep}@{spec}" not in owner:
                problems.append(
                    f"{e.patterns[0]} needs {dep}@{spec}, which yarn.lock has no entry for"
                )

    for section in PACKAGE_SECTIONS:
        deps = package_json.get(section) or {}
        if not isinstance(deps, Mapping):
            problems.append(f"package.json {section} is not an object")
            continue
        for name, rng in sorted(deps.items()):
            if f"{name}@{rng}" not in owner:
                problems.append(
                    f"package.json {section} {name}@{rng} has no entry in yarn.lock"
                )

    for e in entries:
        for text in (*e.patterns, e.version, *e.deps, *e.deps.values()):
            if "(" in text or ")" in text:
                problems.append(f"{text} still carries a peer suffix")
    return problems


# ── the marker ─────────────────────────────────────────────────────────────


def marker_line(sha: str) -> str:
    """The line that ties a yarn.lock to the pnpm lock with this sha256."""
    return f"# derived-from: pnpm-lock.yaml sha256={sha}"


def marker_sha(yarn_text: str) -> str | None:
    """The sha256 a yarn.lock's marker names, or None without a marker."""
    m = _MARKER.search(yarn_text)
    return m.group(1) if m else None


def insert_marker(yarn_text: str, sha: str) -> str:
    """yarn_text with the marker after its "# yarn lockfile v1" line."""
    lines = yarn_text.split("\n")
    if HEADER not in lines:
        raise ConvertError([f"lockgraph's output has no {HEADER!r} line"])
    lines.insert(lines.index(HEADER) + 1, marker_line(sha))
    return "\n".join(lines)


# ── conversion ─────────────────────────────────────────────────────────────


def require_project(src: Path) -> None:
    if not (src / "package.json").is_file() or not (src / PNPM_LOCK).is_file():
        raise Refusal(f"{src} needs a package.json and a {PNPM_LOCK}")


def pnpm_sha(src: Path) -> str:
    return hashlib.sha256((src / PNPM_LOCK).read_bytes()).hexdigest()


def _diagnostic_line(raw: str) -> str:
    """One helper stderr line for a person: lockgraph's JSON diagnostics read as
    `severity CODE: message`, anything else as it was."""
    try:
        d = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(d, dict):
        return raw
    return f"{d.get('severity', 'info')} {d.get('code', '')}: {d.get('message', '')}"


def run_lockgraph(src: Path) -> str:
    """lockgraph's yarn text for src's pnpm lock, through lockgraph-convert.mjs."""
    helper = os.environ.get("PNPM_TO_YARN_HELPER")
    index = os.environ.get("PNPM_TO_YARN_LOCKGRAPH")
    if not helper or not index:
        raise Refusal(
            "PNPM_TO_YARN_HELPER and PNPM_TO_YARN_LOCKGRAPH are not set; run "
            "pnpm-to-yarn, which sets them"
        )
    node = os.environ.get("PNPM_TO_YARN_NODE") or "node"
    try:
        proc = subprocess.run(
            [node, helper, str(src)],
            env={**os.environ, "LOCKGRAPH_INDEX": index},
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise Refusal(f"cannot run {node}: {exc}") from exc
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace")
        lines = [_diagnostic_line(s) for s in stderr.splitlines() if s.strip()]
        raise ConvertError([f"lockgraph failed (exit {proc.returncode})", *lines[-5:]])
    # lockgraph's diagnostics are not shown on success: a peer-carrying lock
    # always draws some (a yarn 1 lock cannot keep peer variants), and the
    # gate is what decides.
    return proc.stdout.decode("utf-8")


def convert_dir(src: Path) -> str:
    """The yarn.lock text for src's pnpm-lock.yaml, marker included.

    Raises Refusal when src cannot be converted, and ConvertError with every
    problem when the conversion or the gate fails."""
    require_project(src)
    package_json = json.loads((src / "package.json").read_text(encoding="utf-8"))
    if declares_pnpm(package_json):
        raise Refusal(PNPM_IN_PACKAGE_MANAGER)
    lock_bytes = (src / PNPM_LOCK).read_bytes()
    try:
        lock_text = lock_bytes.decode("utf-8")
        pnpm = pnpm_pairs(lock_text)
        variants = peer_variant_problems(lock_text)
    except ValueError as exc:
        raise Refusal(str(exc)) from exc
    text = cleanup(run_lockgraph(src))
    try:
        problems = variants + gate(pnpm, text, package_json)
    except ValueError as exc:
        raise ConvertError([f"lockgraph's output is not yarn 1 text: {exc}"]) from exc
    if problems:
        raise ConvertError(problems)
    return insert_marker(text, hashlib.sha256(lock_bytes).hexdigest())


def check_dir(src: Path) -> list[str]:
    """Problems with src's yarn.lock, [] when it is the conversion of the
    current pnpm-lock.yaml. Raises Refusal as convert_dir does."""
    require_project(src)
    if declares_pnpm(json.loads((src / "package.json").read_text(encoding="utf-8"))):
        raise Refusal(PNPM_IN_PACKAGE_MANAGER)
    yarn_path = src / YARN_LOCK
    if not yarn_path.is_file():
        return [f"{YARN_LOCK} is missing; run pnpm-to-yarn convert"]
    yarn_bytes = yarn_path.read_bytes()
    sha = marker_sha(yarn_bytes.decode("utf-8", errors="replace"))
    if sha is None:
        return [
            f"{YARN_LOCK} has no derived-from marker; delete it, or run pnpm-to-yarn convert"
        ]
    if sha != pnpm_sha(src):
        return [f"{YARN_LOCK} is stale; run pnpm-to-yarn convert"]
    try:
        expected = convert_dir(src)
    except ConvertError as exc:
        return exc.problems
    if yarn_bytes != expected.encode("utf-8"):
        return [
            f"{YARN_LOCK} is not the conversion of {PNPM_LOCK}; run pnpm-to-yarn convert"
        ]
    return []


def verify_install(src: Path) -> list[str]:
    """Yarn 1's frozen install of src's package.json and yarn.lock, in a
    temporary folder, with scripts off. Problems, [] when it installs."""
    yarn = os.environ.get("PNPM_TO_YARN_YARN") or "yarn"
    with tempfile.TemporaryDirectory(prefix="pnpm-to-yarn-") as tmp:
        for name in ("package.json", YARN_LOCK):
            shutil.copy(src / name, Path(tmp) / name)
        try:
            proc = subprocess.run(
                [
                    yarn,
                    "install",
                    "--frozen-lockfile",
                    "--ignore-scripts",
                    "--non-interactive",
                ],
                cwd=tmp,
                capture_output=True,
                check=False,
            )
        except OSError as exc:
            raise Refusal(f"cannot run {yarn}: {exc}") from exc
    if proc.returncode != 0:
        tail = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()[-3:]
        return [
            f"yarn install --frozen-lockfile failed (exit {proc.returncode})",
            *tail,
        ]
    return []


# ── command line ──────────────────────────────────────────────────────────


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pnpm-to-yarn",
        description="Write or check a yarn.lock derived from a pnpm-lock.yaml.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (
        ("convert", "write DIR/yarn.lock from DIR/pnpm-lock.yaml"),
        ("check", "pass when DIR/yarn.lock is the current conversion"),
    ):
        p = sub.add_parser(name, help=text, description=text)
        p.add_argument("dir", metavar="DIR", type=Path)
        p.add_argument(
            "--verify-install",
            action="store_true",
            help="also run yarn 1's frozen install of the result, offline of the project",
        )
    args = parser.parse_args(argv)
    src: Path = args.dir
    try:
        if args.command == "convert":
            (src / YARN_LOCK).write_bytes(convert_dir(src).encode("utf-8"))
            print(f"wrote {src / YARN_LOCK}")
            problems: list[str] = []
        else:
            problems = check_dir(src)
        if not problems and args.verify_install:
            problems = verify_install(src)
    except Refusal as exc:
        print(f"pnpm-to-yarn: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"pnpm-to-yarn: {exc}", file=sys.stderr)
        return 2
    except ConvertError as exc:
        problems = exc.problems
    for problem in problems:
        print(f"pnpm-to-yarn: {problem}", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
