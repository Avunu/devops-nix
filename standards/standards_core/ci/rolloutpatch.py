"""The publish side of a release-driven rollout (DESIGN §8.1, §16.B).

An engine's rollout workflow plans each consumer's move to a release in a job that holds
no write token and no secret: it runs the consumer's own code (its flake, the product's
rollout steps and sync) through ``<cli> repo rollout --emit-patch`` and hands over a
patch. Its publish job holds the token, so before the token is minted it runs
``<cli> ci verify-rollout-patch`` from the tag's own tools and acts only on the decision.
The patch is never trusted; it is checked against the base tree the job checked out
itself:

a. **Hygiene.** Applied to the base in a temporary index (``git read-tree <base>``,
   ``git apply --cached``): every entry it adds or changes is a regular ``100644`` file
   (no symlink, executable bit, submodule or mode change); a deletion removes a regular
   file or a link; no rename or copy; no absolute path, ``..``, control character or
   ``.git`` component. ``git write-tree`` on that index is the ``tree_id`` the job
   re-derives.
b. **Lock files** are the only content taken from the plan: ``flake.lock`` and the
   paths the product's ``ci.rollout_lock_paths`` names (none by default).

   - ``flake.lock``: the root's engine node locks ``engine.repo`` at exactly the tag's
     commit; every node reachable from the root other than through the engine is the
     base's (``standards-profile`` included); the nodes under the engine are the
     engine's own ``flake.lock`` at the tag, except a ``follows`` the base already had.
     The engine node's ``original`` is the base's, or a move the product's
     ``ci.rollout_original_move`` allows.
   - Every other lock path is judged by the product's ``ci.rollout_lock_rules``: its
     ``reject`` reasons reject, its ``needs-review`` reasons go to a person. A product
     that names no lock path takes nothing else from the plan: a change to any other
     lock file must be what sync renders, which it never is for a file a lock command
     writes, so it is ``reject``.
c. **Every other path** is computed here with this (the tag's) sync engine, the plan
   ``sync --check`` builds, from the base tree plus the verified lock files. The
   patch's content for it must be those bytes; a path the engine does not change is
   ``reject``. A ``.json`` file that differs only in layout (the same data) is
   ``needs-review``. As a second line, a local region and the text outside a
   ``sentinel`` or ``blocks`` file's managed blocks stay as the base has them (sync
   only ever removes a line outside a block), and a seed is only ever created.
d. ``sync --check --expect-rev <tag sha>`` (the same checks, in process) passes on the
   result. A problem the base already has, word for word, is ``needs-review``.

The decision (``--out``, a JSON object) is ``publish`` | ``needs-review`` | ``reject``
| ``noop`` (an empty patch), with ``reasons``, ``patch_sha256``, ``tree_id``,
``branch`` (``standards/<engine>``), ``title``, ``body``, ``merge_method`` (the base's
first ``repo-policy.merge-methods``), ``automerge`` (whether every enabled gate's check
is required on the integration branch, the auto-merge safety rule) and ``legacy_prs``
(the open ``standards/<engine>-v*`` pull requests the one branch replaces). The step
exits 0 with any decision, and writes ``decision``, ``tree_id`` and ``patch_sha256`` to
``$GITHUB_OUTPUT``; 2 is a bad argument and 3 an environment error. It runs no nix, uv
or npm, and makes no write call: its GitHub reads (the engine's ``flake.lock`` at the
tag, the branch rules, the open pull requests) go through ``gh`` with the job's
read-only token. The ``body`` shows each needs-review reason as inline code: reasons
carry names and paths the plan chose.

``<cli> ci rollout-contract`` prints ``CONTRACT``: the rollout workflow's resolve job
skips a tag whose tools lack it (or print another number).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

from standards_core.common import flakelock, github
from standards_core.common.repo import NO_AUTO_MAINTENANCE
from standards_core.common.report import (
    INVALID,
    ConfigError,
    EnvError,
    StandardsError,
)

if TYPE_CHECKING:
    from standards_core.ci.relock import Verification
    from standards_core.common.repoconfig import RepoConfig
    from standards_core.product import Product
    from standards_core.scaffold.engine import Plan

#: What the rollout workflow's resolve job asks of a tag's tools (``ci rollout-contract``).
CONTRACT = 1

PUBLISH, REVIEW, REJECT, NOOP = "publish", "needs-review", "reject", "noop"
FLAKE_LOCK = "flake.lock"

_SHA = re.compile(r"[0-9a-f]{40}")
_TAG = re.compile(r"v\d+\.\d+\.\d+")
_REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_FORBIDDEN_HEADERS = (
    (b"rename from ", "renames a file"),
    (b"rename to ", "renames a file"),
    (b"copy from ", "copies a file"),
    (b"copy to ", "copies a file"),
    (b"similarity index ", "renames or copies a file"),
    (b"dissimilarity index ", "rewrites a file as a rename"),
    (b"old mode ", "changes a file mode"),
    (b"new mode ", "changes a file mode"),
    (b"Subproject commit ", "touches a submodule"),
)
_NODE = frozenset({"inputs", "locked", "original", "flake"})
_ENGINE_LOCKED = frozenset({"type", "owner", "repo", "rev", "narHash", "lastModified"})
# What sync's --check reads from the environment that would weaken it here.
_UNSAFE_ENV = ("ALLOW_SKEW", "URL_OVERRIDE")


def branch(product: Product) -> str:
    """The one branch a rollout of the engine uses."""
    return f"standards/{product.engine.flake_input}"


def legacy_prefix(product: Product) -> str:
    """The per-release branches (``standards/<engine>-vX.Y.Z``) the one branch
    replaces."""
    return f"standards/{product.engine.flake_input}-v"


def subject(product: Product) -> str:
    """The subject every rollout commit of the engine starts with."""
    return f"chore(deps): {product.engine.flake_input}"


def lock_paths(product: Product) -> tuple[str, ...]:
    """The paths whose content a rollout takes from the plan: ``flake.lock`` and
    ``ci.rollout_lock_paths``."""
    return (FLAKE_LOCK, *product.ci.rollout_lock_paths)


def is_lock(product: Product, path: str) -> bool:
    from standards_core.scaffold import globs

    return path == FLAKE_LOCK or globs.match_any(product.ci.rollout_lock_paths, path)


@dataclass
class Result:
    """What ``verify`` found; ``decision()`` folds it into one word."""

    rejects: list[str] = field(default_factory=list)
    reviews: list[str] = field(default_factory=list)
    empty: bool = False

    def decision(self) -> str:
        if self.rejects:
            return REJECT
        if self.empty:
            return NOOP
        return REVIEW if self.reviews else PUBLISH

    def reasons(self) -> list[str]:
        lines = [f"reject: {r}" for r in self.rejects]
        lines += [f"needs-review: {r}" for r in self.reviews]
        return list(dict.fromkeys(lines))


@dataclass(frozen=True)
class LockReview:
    """What a product's ``ci.rollout_lock_rules`` judges: the lock files (beyond
    ``flake.lock``) a rollout patch changes, against the base.

    ``root`` is the consumer checked out at ``base_sha`` (read it, never write it);
    ``rc`` its configuration at the base. ``base`` holds every tracked path at the base
    that ``ci.rollout_lock_paths`` names, and ``changes`` each one the patch adds,
    changes or deletes: its bytes after the patch, ``None`` for a deletion. ``tag`` and
    ``tag_sha`` are the engine release the rollout moves to.
    """

    product: Product = field(repr=False)
    root: Path
    rc: RepoConfig = field(repr=False)
    base_sha: str
    tag: str
    tag_sha: str
    base: Mapping[str, bytes]
    changes: Mapping[str, bytes | None]


# --- git -------------------------------------------------------------------------------


def _git(
    cwd: Path, *args: str, env: dict | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    """``git`` in ``cwd``, bytes out. No hook, fsmonitor or maintenance of the checkout
    runs."""
    cmd = [
        "git",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
        *NO_AUTO_MAINTENANCE,
        "-C",
        str(cwd),
        *args,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, env=env, check=False)
    except FileNotFoundError as e:
        raise EnvError("git is not on PATH") from e
    if check and proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace").strip()
        raise EnvError(f"git {' '.join(args)}: {stderr}")
    return proc


def _show(cwd: Path, rev: str, path: str) -> bytes | None:
    proc = _git(cwd, "cat-file", "blob", f"{rev}:{path}", check=False)
    return proc.stdout if proc.returncode == 0 else None


@contextlib.contextmanager
def _worktree(repo_dir: Path, rev: str, parent: Path, name: str) -> Iterator[Path]:
    """A detached work tree of ``repo_dir`` at ``rev``, removed afterwards."""
    path = parent / name
    _git(repo_dir, "worktree", "add", "-q", "--force", "--detach", str(path), rev)
    try:
        yield path
    finally:
        _git(repo_dir, "worktree", "remove", "--force", str(path), check=False)
        shutil.rmtree(path, ignore_errors=True)
        _git(repo_dir, "worktree", "prune", check=False)


@contextlib.contextmanager
def _safe_env(product: Product) -> Iterator[None]:
    names = [f"{product.identity.env_prefix}_{suffix}" for suffix in _UNSAFE_ENV]
    saved = {k: os.environ.pop(k) for k in names if k in os.environ}
    try:
        yield
    finally:
        os.environ.update(saved)


# --- a: hygiene ------------------------------------------------------------------------


def header_problems(patch: bytes) -> list[str]:
    """What the patch's extended headers do that a rollout never does."""
    out: list[str] = []
    for line in patch.split(b"\n"):
        for prefix, what in _FORBIDDEN_HEADERS:
            if line.startswith(prefix) and f"the patch {what}" not in out:
                out.append(f"the patch {what}")
        if line.startswith(b"new file mode "):
            mode = line[len(b"new file mode ") :].strip()
            if mode != b"100644":
                out.append(
                    f"the patch creates a file with mode {mode.decode(errors='replace')}"
                )
        if line.startswith(b"deleted file mode "):
            mode = line[len(b"deleted file mode ") :].strip()
            if mode not in (b"100644", b"120000"):
                out.append(
                    "the patch deletes an entry of mode"
                    f" {mode.decode(errors='replace')}"
                )
    return out


def path_problem(path: str) -> str | None:
    pure = PurePosixPath(path)
    if not path or pure.is_absolute() or path.startswith("/"):
        return f"{path!r} is an absolute path"
    if ".." in pure.parts or "." in path.split("/"):
        return f"{path!r} leaves the repository"
    if _CONTROL.search(path) or "�" in path:
        return f"{path!r} holds a control character or is not UTF-8"
    if any(part.rstrip(". ").casefold() == ".git" for part in pure.parts):
        return f"{path!r} is inside .git"
    return None


def parse_raw(raw: bytes) -> list[tuple[str, str, str, str]]:
    """``git diff-index --raw -z``: ``[(old mode, new mode, status, path)]``."""
    out = []
    fields = raw.split(b"\0")
    i = 0
    while i < len(fields) - 1:
        meta = fields[i].decode()
        if not meta.startswith(":"):
            raise EnvError(f"git diff-index printed {meta!r}")
        old_mode, new_mode, _old, _new, status = meta[1:].split(" ")
        path = fields[i + 1].decode("utf-8", errors="replace")
        out.append((old_mode, new_mode, status[:1], path))
        i += 2
    return out


def entry_problem(old_mode: str, new_mode: str, status: str, path: str) -> str | None:
    if status == "A" and new_mode != "100644":
        return f"{path}: created with mode {new_mode}, not a regular 100644 file"
    if status == "M" and (old_mode, new_mode) != ("100644", "100644"):
        return f"{path}: mode {old_mode} -> {new_mode}, not a regular 100644 file"
    if status == "D" and old_mode not in ("100644", "120000"):
        return f"{path}: deletes an entry of mode {old_mode}"
    if status not in ("A", "M", "D"):
        return f"{path}: change of type {status}"
    return None


# --- b: flake.lock -----------------------------------------------------------------------


def _canonical(
    lock: dict, ref: Any, stack: tuple[str, ...] = (), memo: dict | None = None
) -> Any:
    """A lock node's subtree with node names taken out, so a renumbered node compares
    equal."""
    if isinstance(ref, list):
        return ["follows", *ref]
    if not isinstance(ref, str) or ref in stack or len(stack) > 64:
        raise ValueError(f"node reference {ref!r} is not a node, or loops")
    memo = {} if memo is None else memo
    if ref in memo:
        return memo[ref]
    node = lock["nodes"].get(ref)
    if not isinstance(node, dict):
        raise TypeError(f"no node {ref!r}")
    inputs = node.get("inputs") or {}
    if not isinstance(inputs, dict):
        raise TypeError(f"node {ref!r} has inputs that are not a table")
    memo[ref] = {
        **{k: v for k, v in node.items() if k != "inputs"},
        "inputs": {
            k: _canonical(lock, v, (*stack, ref), memo)
            for k, v in sorted(inputs.items())
        },
    }
    return memo[ref]


def _reachable(lock: dict) -> set[str]:
    seen: set[str] = set()
    todo = [lock["root"]]
    while todo:
        name = todo.pop()
        if name in seen or not isinstance(name, str):
            continue
        seen.add(name)
        node = lock["nodes"].get(name) or {}
        for ref in (node.get("inputs") or {}).values():
            if isinstance(ref, str):
                todo.append(ref)
    return seen


def _ref_at(lock: dict, path: list[str]) -> Any:
    """The raw reference at input ``path`` (the last step not resolved), or ``None``."""
    try:
        parent = flakelock.node_at(lock, path[:-1])
    except EnvError:
        return None
    if parent is None:
        return None
    return (parent[1].get("inputs") or {}).get(path[-1])


def _engine_subtree(
    engine: str,
    new: dict,
    node: dict,
    own: dict,
    own_node: dict,
    base: dict,
    path: list[str],
    budget: list[int],
) -> list[str]:
    """The nodes under the consumer's engine node against the engine's own lock at the
    tag. ``budget`` bounds the walk: a lock of shared nodes is a tree exponentially
    larger."""
    where = "/".join(path)
    budget[0] -= 1
    if len(path) > 32 or budget[0] < 0:
        return [f"flake.lock: {where} is nested too deep, or the lock too large"]
    n_inputs, o_inputs = node.get("inputs") or {}, own_node.get("inputs") or {}
    if not isinstance(n_inputs, dict) or set(n_inputs) != set(o_inputs):
        return [
            f"flake.lock: {where} has other inputs than {engine}'s own lock at the tag"
        ]
    out: list[str] = []
    for name in sorted(n_inputs):
        nr, orf = n_inputs[name], o_inputs[name]
        here = [*path, name]
        at = "/".join(here)
        if isinstance(nr, list):
            if isinstance(orf, list) and nr == [engine, *orf]:
                continue
            if _ref_at(base, here) == nr:
                continue  # a follows the consumer's flake.nix sets, as at the base
            out.append(
                f"flake.lock: {at} follows {nr}, which neither the tag nor the base does"
            )
            continue
        if isinstance(orf, list) or not isinstance(nr, str):
            out.append(
                f"flake.lock: {at} is a node where {engine}'s lock follows {orf}"
            )
            continue
        nn, onode = new["nodes"].get(nr), own["nodes"].get(orf)
        if not isinstance(nn, dict) or not isinstance(onode, dict):
            out.append(f"flake.lock: {at} names a node the lock does not have")
            continue
        if set(nn) - _NODE or any(
            nn.get(k) != onode.get(k) for k in ("locked", "original", "flake")
        ):
            out.append(
                f"flake.lock: {at} is not what {engine}'s own lock at the tag locks"
            )
            continue
        out += _engine_subtree(engine, new, nn, own, onode, base, here, budget)
    return out


def flake_lock_problems(
    product: Product,
    base_text: str | None,
    new_text: str | None,
    tag_sha: str,
    engine_lock: dict,
) -> list[str]:
    """Why ``new_text`` is not ``base_text`` with the engine moved to ``tag_sha``
    (reject). ``engine_lock`` is the engine's own ``flake.lock`` at the tag."""
    engine = product.engine.flake_input
    want = tuple(product.engine.repo.lower().split("/", 1))
    if base_text is None or new_text is None:
        return ["flake.lock: the base and the result must both have one"]
    try:
        base = flakelock.parse(base_text, "the base's flake.lock")
        new = flakelock.parse(new_text, "flake.lock")
    except EnvError as e:
        return [str(e)]
    out: list[str] = []
    if new.get("version") != base.get("version") or set(new) != set(base):
        out.append("flake.lock: its version or top-level keys differ from the base's")
    nroot, broot = new["nodes"].get(new["root"]), base["nodes"].get(base["root"])
    if (
        not isinstance(nroot, dict)
        or not isinstance(broot, dict)
        or set(nroot) - {"inputs"}
    ):
        return [*out, "flake.lock: the root node is not a table of inputs"]
    nin, bin_ = nroot.get("inputs") or {}, broot.get("inputs") or {}
    if set(nin) != set(bin_):
        differ = sorted(set(nin) ^ set(bin_))
        out.append(f"flake.lock: the root inputs differ from the base's ({differ})")
    ref, bref = nin.get(engine), bin_.get(engine)
    node = new["nodes"].get(ref) if isinstance(ref, str) else None
    bnode = base["nodes"].get(bref) if isinstance(bref, str) else None
    if not isinstance(node, dict) or not isinstance(bnode, dict):
        return [
            *out,
            f"flake.lock: {engine} is not a node of the root, here or at the base",
        ]
    locked = node.get("locked") if isinstance(node.get("locked"), dict) else {}
    owner_repo = (
        str(locked.get("owner", "")).lower(),
        str(locked.get("repo", "")).lower(),
    )
    if (
        locked.get("type") != "github"
        or owner_repo != want
        or locked.get("rev") != tag_sha
        or set(locked) - _ENGINE_LOCKED
    ):
        shown = json.dumps(locked, sort_keys=True)[:200]
        out.append(
            f"flake.lock: {engine} is locked as {shown}, not"
            f" github:{product.engine.repo} at {tag_sha}"
        )
    original, borig = node.get("original"), bnode.get("original")
    moved = (
        original != borig
        and isinstance(original, dict)
        and isinstance(borig, dict)
        and product.ci.rollout_original_move(borig, original)
    )
    if (
        set(node) - _NODE
        or (original != borig and not moved)
        or node.get("flake") != bnode.get("flake")
    ):
        out.append(
            f"flake.lock: {engine}'s original or flake attribute differs from the base's"
        )
    own_root = engine_lock["nodes"].get(engine_lock["root"]) or {}
    out += _engine_subtree(
        engine, new, node, engine_lock, own_root, base, [engine], [4096]
    )
    for name in sorted(set(nin) & set(bin_)):
        if name == engine:
            continue
        try:
            same = _canonical(new, nin[name]) == _canonical(base, bin_[name])
        except (TypeError, ValueError) as e:
            out.append(f"flake.lock: {name}: {e}")
            continue
        if not same:
            out.append(
                f"flake.lock: the root input {name} (or a node under it) differs from"
                " the base's"
            )
    extra = set(new["nodes"]) - _reachable(new)
    if extra:
        out.append(
            f"flake.lock: nodes no input reaches: {', '.join(sorted(extra)[:5])}"
        )
    return out


# --- c: the render -----------------------------------------------------------------------


def _region_marker(product: Product) -> re.Pattern[str]:
    local = re.escape(product.markers.local)
    return re.compile(
        rf"^[ \t]*(?:#|//|<!--) {local}-(?P<kind>begin|end) "
        r"(?P<name>[A-Za-z0-9_-]+)[ \t]*(?:-->)?[ \t]*$"
    )


def _regions(product: Product, text: str) -> dict[str, list[str]]:
    pattern = _region_marker(product)
    out: dict[str, list[str]] = {}
    current = None
    for line in text.splitlines():
        m = pattern.match(line)
        if m and m["kind"] == "begin":
            current = m["name"]
            out.setdefault(current, [])
        elif m:
            current = None
        elif current is not None:
            out[current].append(line)
    return out


def _block_pairs(
    product: Product, strategy: str
) -> list[tuple[re.Pattern, re.Pattern]]:
    """The begin and end line patterns of the managed blocks of a ``strategy`` file."""

    def anywhere(template: str) -> re.Pattern[str]:
        before, _, after = template.partition("{name}")
        return re.compile(
            r"^\s*\S*\s*" + re.escape(before) + r"[a-z0-9][a-z0-9-]*" + re.escape(after)
        )

    markers = product.markers
    pairs = [
        (anywhere(markers.block_begin), anywhere(markers.block_end)),
        (anywhere(markers.html_begin), anywhere(markers.html_end)),
    ]
    if strategy == "blocks":
        pairs += [
            (
                re.compile(r"^\s*" + re.escape(b) + r"\s*$"),
                re.compile(r"^\s*" + re.escape(e) + r"\s*$"),
            )
            for b, e in product.ci.rollout_block_markers
        ]
    return pairs


def _outside(
    pairs: list[tuple[re.Pattern, re.Pattern]], text: str
) -> tuple[int, list[str]] | None:
    """``(blocks, lines outside them)``; ``None`` when a block does not close."""
    out: list[str] = []
    blocks = 0
    end: re.Pattern | None = None
    for line in text.split("\n"):
        if end is not None:
            if end.match(line):
                end = None
            continue
        opened = next((e for b, e in pairs if b.match(line)), None)
        if opened is not None:
            end = opened
            blocks += 1
            continue
        out.append(line)
    return None if end is not None else (blocks, out)


def _subsequence(short: list[str], long: list[str]) -> bool:
    it = iter(long)
    return all(any(line == other for other in it) for line in short)


def second_line(
    product: Product,
    path: str,
    strategy: str,
    before: str | None,
    after: str | None,
    removes: bool = False,
) -> list[str]:
    """Rules the render already keeps, checked again on the patch itself. Outside the
    managed blocks of a ``blocks`` or ``sentinel`` file the text stays as it was;
    ``removes`` (a ``sentinel`` entry with ``absorb`` or ``claims``) allows it to lose
    lines, never to gain or change one."""
    out = []
    local = f"{product.markers.local}-begin"
    if before is not None and local in before:
        after_regions = _regions(product, after or "")
        for name, body in _regions(product, before).items():
            if after_regions.get(name, []) != body and (
                after is not None or any(x.strip() for x in body)
            ):
                out.append(
                    f"{path}: changes the {product.markers.local} region {name!r}"
                )
    if strategy == "seed" and before is not None and after != before:
        out.append(f"{path}: changes a seed file, which sync only ever creates")
    if strategy in ("blocks", "sentinel") and before is not None and after is not None:
        pairs = _block_pairs(product, strategy)
        b, a = _outside(pairs, before), _outside(pairs, after)
        # Sync leaves the text outside a block alone, except that absorb and claims
        # remove lines there (a line a block now holds, an input a block claims); a
        # block it inserts brings no comparison.
        same = _subsequence if removes else (lambda x, y: x == y)
        if (
            b is not None
            and a is not None
            and b[0]
            and a[0] == b[0]
            and not same(a[1], b[1])
        ):
            out.append(f"{path}: changes text outside its managed blocks")
    return out


def _decode(data: bytes | None, path: str) -> str | None:
    if data is None:
        return None
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError(f"{path} is not UTF-8 text") from e


def _sync_args(product: Product, expect_rev: str = "") -> argparse.Namespace:
    """The arguments of ``<cli> sync --check --expect-rev <rev>``: its defaults,
    the product's sync flags included."""
    from standards_core.commands import sync

    parser = argparse.ArgumentParser(add_help=False)
    sync.register(parser.add_subparsers(dest="command"), product)
    args = parser.parse_args(["sync", "--check", "--expect-rev", expect_rev])
    args.product = product
    args.profile_dir = None
    return args


def _plan(product: Product, root: Path, expect_rev: str = "") -> Plan:
    from standards_core.commands import sync

    return sync._build(product, root, _sync_args(product, expect_rev))


def removes_lines(entry: object) -> bool:
    """Whether sync may remove lines outside the managed blocks of ``entry``'s file:
    a ``sentinel`` entry with ``absorb`` or ``claims``."""
    return getattr(entry, "strategy", "") == "sentinel" and bool(
        getattr(entry, "absorb", False) or getattr(entry, "claims", None)
    )


def rendered_changes(
    product: Product, root: Path
) -> tuple[dict[str, tuple[str | None, str, bool]], list[str]]:
    """``({path: (wanted, strategy, removes)}, invalid)``: what sync's plan changes in
    ``root``, lock files aside, and what it cannot render (exit 2 items). ``removes``
    is ``removes_lines`` of the item's manifest entry."""
    plan = _plan(product, root)
    out: dict[str, tuple[str | None, str, bool]] = {}
    invalid = []
    for item in plan.items:
        if item.code >= INVALID:
            invalid.append(f"{item.path}: {item.problem}")
        elif (
            item.command is None
            and item.wanted != item.current
            and not is_lock(product, item.path)
        ):
            out.setdefault(
                item.path, (item.wanted, item.strategy, removes_lines(item.entry))
            )
    return out, invalid


def check_problems(product: Product, root: Path, expect_rev: str) -> list[str]:
    """What ``sync --check --expect-rev`` reports in ``root``, one line each."""
    from standards_core.common import skew
    from standards_core.scaffold import engine

    plan = _plan(product, root, expect_rev)
    items = [
        *plan.problems,
        *engine.lock_problems(plan),
        *engine.untracked_lock_problems(plan),
        *skew.problems(product, plan, expect_rev),
    ]
    return [f"{i.path}: {i.problem or 'drift'}" for i in items]


def _same_json(product: Product, path: str, a: str, b: str) -> bool:
    from standards_core.scaffold import semantic

    fmt = semantic.kind(product, path)
    if fmt not in ("json", "jsonc"):
        return False
    try:
        return semantic.parse(a, fmt) == semantic.parse(b, fmt)
    except ValueError:
        return False


# --- GitHub reads ------------------------------------------------------------------------


def fetch_engine_lock(product: Product, tag_sha: str) -> dict:
    """The engine's own ``flake.lock`` at ``tag_sha``."""
    engine = product.engine
    endpoint = f"repos/{engine.repo}/contents/flake.lock?ref={tag_sha}"
    doc = github.get(endpoint) or {}
    label = f"{engine.flake_input}'s flake.lock at {tag_sha}"
    try:
        text = base64.b64decode(doc.get("content", "")).decode()
    except (ValueError, UnicodeDecodeError) as e:
        raise EnvError(f"{label}: {e}") from e
    return flakelock.parse(text, label)


def legacy_prs(product: Product, repo: str) -> list[int]:
    """The open pull requests of the per-release branches ``standards/<engine>-v*``."""
    try:
        endpoint = f"repos/{repo}/pulls?state=open&per_page=100"
        pulls = github.get(endpoint, paginate=True) or []
    except github.GitHubError:
        return []
    out = []
    for pr in pulls:
        head = pr.get("head") or {}
        same_repo = str((head.get("repo") or {}).get("full_name", "")).lower()
        if same_repo == repo.lower() and str(head.get("ref", "")).startswith(
            legacy_prefix(product)
        ):
            out.append(int(pr["number"]))
    return sorted(out)


# --- the step ----------------------------------------------------------------------------


@dataclass
class Request:
    repo: str
    base_sha: str
    tag: str
    tag_sha: str
    patch: Path
    worktree: Path

    def validate(self) -> None:
        if not _REPO.fullmatch(self.repo):
            raise ConfigError(f"--repo {self.repo!r} is not <owner>/<repo>")
        for name, value in (("--base-sha", self.base_sha), ("--tag-sha", self.tag_sha)):
            if not _SHA.fullmatch(value):
                raise ConfigError(f"{name} {value!r} is not a full commit SHA")
        if not _TAG.fullmatch(self.tag):
            raise ConfigError(f"--tag {self.tag!r} is not a release tag vX.Y.Z")


def _lock_rules(
    product: Product,
    req: Request,
    res: Result,
    rc: RepoConfig,
    repo_dir: Path,
    changes: dict[str, str],
    after: Any,
) -> None:
    """The lock paths beyond ``flake.lock``: the product's ``ci.rollout_lock_rules``."""
    from standards_core.scaffold import globs

    paths = sorted(p for p in changes if p != FLAKE_LOCK and is_lock(product, p))
    if not paths:
        return
    rules = product.ci.rollout_lock_rules
    if rules is None:  # Product validation pairs the two; a lock path needs its rules.
        res.rejects += [f"{p}: no rule judges this lock file" for p in paths]
        return
    listed = _git(repo_dir, "ls-files", "-z").stdout.decode("utf-8", errors="replace")
    tracked = [
        p
        for p in listed.split("\0")
        if p and globs.match_any(product.ci.rollout_lock_paths, p)
    ]
    base = {p: _show(repo_dir, req.base_sha, p) or b"" for p in tracked}
    review = LockReview(
        product=product,
        root=repo_dir,
        rc=rc,
        base_sha=req.base_sha,
        tag=req.tag,
        tag_sha=req.tag_sha,
        base=base,
        changes={p: after(p) for p in paths},
    )
    found: Verification = rules(review)
    res.rejects += list(found.rejects)
    res.reviews += list(found.reviews)


def _verify_trees(
    product: Product,
    req: Request,
    res: Result,
    facts: dict,
    changes: dict[str, str],
    repo_dir: Path,
    result_root: Path,
    expected_root: Path,
    engine_lock: dict | None,
) -> None:
    from standards_core.common import repoconfig

    def after(path: str) -> bytes | None:
        return None if changes.get(path) == "D" else (result_root / path).read_bytes()

    try:
        rc = repoconfig.load(product, repo_dir)
    except StandardsError as e:
        res.rejects.append(
            f"the base's [tool.{product.identity.table}] does not load: {e}"
        )
        return
    methods = rc.cfg.get("repo-policy", {}).get("merge-methods") or ["squash"]
    facts["merge_method"] = methods[0]
    facts["integration"] = rc.integration

    # b: the lock files, and the base plus them is what the engine renders from.
    if engine_lock is None:
        engine_lock = fetch_engine_lock(product, req.tag_sha)
    base_flake = _show(repo_dir, req.base_sha, FLAKE_LOCK)
    new_flake = after(FLAKE_LOCK) if FLAKE_LOCK in changes else base_flake
    res.rejects += flake_lock_problems(
        product,
        base_flake.decode(errors="replace") if base_flake is not None else None,
        new_flake.decode(errors="replace") if new_flake is not None else None,
        req.tag_sha,
        engine_lock,
    )
    _lock_rules(product, req, res, rc, repo_dir, changes, after)
    if res.rejects:
        return
    for path in sorted(p for p in changes if is_lock(product, p)):
        data = after(path)
        if data is None:
            _git(expected_root, "rm", "-q", "--cached", "--ignore-unmatch", "--", path)
            (expected_root / path).unlink(missing_ok=True)
        else:
            (expected_root / path).parent.mkdir(parents=True, exist_ok=True)
            (expected_root / path).write_bytes(data)
            _git(expected_root, "add", "--", path)

    # c: every other path is what the tag's sync renders.
    try:
        wanted, invalid = rendered_changes(product, expected_root)
    except StandardsError as e:
        res.rejects.append(f"sync cannot render the base with the new locks: {e}")
        return
    res.rejects += [f"sync cannot render {p}" for p in invalid]
    for path in sorted(p for p in changes if not is_lock(product, p)):
        if path not in wanted:
            res.rejects.append(
                f"{path}: changed, but {req.tag}'s sync does not change it"
            )
            continue
        want, strategy, removes = wanted[path]
        try:
            got = _decode(after(path), path)
            before = _decode(_show(repo_dir, req.base_sha, path), path)
        except ValueError as e:
            res.rejects.append(str(e))
            continue
        if want is None or got is None:
            if want != got:
                did = "deleted" if got is None else "kept"
                does = "writes" if got is None else "deletes"
                res.rejects.append(f"{path}: {did}, but sync {does} it")
            continue
        if got != want:
            # A merged JSON file is settled by a formatter after sync writes it; the same
            # data in another layout is for a person to look at. Anything else (YAML and
            # TOML, whose comments could carry anything) must be the render's bytes.
            if _same_json(product, path, got, want):
                res.reviews.append(
                    f"{path} differs from {req.tag}'s render only in formatting"
                )
            else:
                res.rejects.append(
                    f"{path}: differs from what {req.tag}'s sync renders"
                )
                continue
        res.rejects += second_line(product, path, strategy, before, got, removes)
    for path in sorted(set(wanted) - set(changes)):
        res.rejects.append(f"{path}: {req.tag}'s sync changes it, the patch does not")
    if res.rejects:
        return

    # d: sync --check on the result.
    try:
        left = check_problems(product, result_root, req.tag_sha)
    except StandardsError as e:
        res.rejects.append(f"sync --check fails on the result: {e}")
        return
    if left:
        try:
            before_lines = set(check_problems(product, repo_dir, req.tag_sha))
        except StandardsError:
            before_lines = set()
        for line in left:
            if line in before_lines:
                res.reviews.append(f"sync --check on the base reports this too: {line}")
            else:
                res.rejects.append(f"sync --check on the result: {line}")

    # The auto-merge safety rule, read from the integration branch's rules.
    try:
        facts["automerge"] = github.gates_protected(
            product, req.repo, rc.integration, rc.gates
        )
    except EnvError:
        facts["automerge"] = False


def verify(
    product: Product, req: Request, engine_lock: dict | None = None
) -> tuple[Result, dict]:
    """Check ``req``'s patch; returns the result and the facts the decision carries."""
    req.validate()
    res = Result()
    facts: dict[str, Any] = {
        "patch_sha256": "",
        "tree_id": "",
        "merge_method": "squash",
        "automerge": False,
        "integration": "",
    }
    try:
        patch = req.patch.read_bytes()
    except OSError as e:
        raise ConfigError(f"--patch {req.patch}: {e.strerror or e}") from e
    facts["patch_sha256"] = hashlib.sha256(patch).hexdigest()
    repo_dir = req.worktree.resolve()
    head = _git(repo_dir, "rev-parse", "HEAD").stdout.decode().strip()
    if head != req.base_sha:
        res.rejects.append(
            f"the checkout is at {head[:12]}, not the base {req.base_sha[:12]}"
        )
        return res, facts
    if not patch.strip():
        res.empty = True
        return res, facts
    version = product.identity.version
    if req.tag != f"v{version}":
        res.rejects.append(
            f"this {product.identity.distribution} is v{version}, not {req.tag}'s"
        )
    res.rejects += header_problems(patch)
    prefix = f"{product.identity.name}-verify-"
    with (
        tempfile.TemporaryDirectory(prefix=prefix) as tmp_name,
        _safe_env(product),
    ):
        tmp = Path(tmp_name)
        (tmp / "patch").write_bytes(patch)
        env = {**os.environ, "GIT_INDEX_FILE": str(tmp / "index")}
        _git(repo_dir, "read-tree", req.base_sha, env=env)
        applied = _git(
            repo_dir,
            "apply",
            "--cached",
            "--whitespace=nowarn",
            str(tmp / "patch"),
            env=env,
            check=False,
        )
        if applied.returncode != 0:
            why = applied.stderr.decode(errors="replace").strip()[:300]
            res.rejects.append(f"the patch does not apply to the base: {why}")
            return res, facts
        raw = _git(
            repo_dir,
            "diff-index",
            "--cached",
            "--raw",
            "-z",
            "--no-renames",
            "--full-index",
            req.base_sha,
            env=env,
        ).stdout
        entries = parse_raw(raw)
        facts["tree_id"] = _git(repo_dir, "write-tree", env=env).stdout.decode().strip()
        if not entries:
            res.empty = True
            return res, facts
        for old_mode, new_mode, status, path in entries:
            problem = path_problem(path) or entry_problem(
                old_mode, new_mode, status, path
            )
            if problem:
                res.rejects.append(problem)
        if res.rejects:
            return res, facts
        changes = {path: status for _o, _n, status, path in entries}
        with (
            _worktree(repo_dir, req.base_sha, tmp, "result") as result_root,
            _worktree(repo_dir, req.base_sha, tmp, "expected") as expected_root,
        ):
            # Index and files of the result set to the patched tree; HEAD stays.
            _git(result_root, "read-tree", "-m", "-u", "HEAD", facts["tree_id"])
            _verify_trees(
                product,
                req,
                res,
                facts,
                changes,
                repo_dir,
                result_root,
                expected_root,
                engine_lock,
            )
    return res, facts


def code_span(text: str) -> str:
    """``text`` as one inline code span: a reason names packages and paths the plan
    chose, so no link, mention, HTML or emphasis in it renders (backticks become ``'``,
    lines one line)."""
    text = " ".join(text.replace("`", "'").split())
    return f"`{text}`" if text else ""


def body(product: Product, req: Request, res: Result, integration: str) -> str:
    engine = product.engine
    name = engine.flake_input
    release = f"https://github.com/{engine.repo}/releases/tag/{req.tag}"
    on = f" on `{integration}`" if integration else ""
    moves = (
        f"Moves {name} to [{req.tag}]({release}) (`{req.tag_sha[:12]}`): the"
        f" `flake.lock` bump, the lock updates and `{product.identity.sync_command}`,"
        " in one commit."
    )
    planned = (
        f"Planned from `{req.base_sha[:12]}`{on} by {name}'s rollout with no write"
        " token, and verified before it was pushed: the lock files come from the plan,"
        f" and every other file is what {req.tag}'s `{product.identity.cli} sync`"
        " renders."
    )
    lines = [moves, "", planned]
    if res.reviews:
        lines += ["", "**Needs review:**", *[f"- {code_span(r)}" for r in res.reviews]]
    lines += [
        "",
        (
            f"`{branch(product)}` belongs to the rollout: a commit by anyone else"
            " pauses it on this repository."
        ),
    ]
    return "\n".join(lines)


def decision_doc(product: Product, req: Request, res: Result, facts: dict) -> dict:
    from standards_core.common import repoconfig

    decision = res.decision()
    if not facts.get("integration"):
        with contextlib.suppress(StandardsError, KeyError):
            rc = repoconfig.load(product, req.worktree.resolve())
            facts["integration"] = rc.integration
    return {
        "decision": decision,
        "reasons": res.reasons(),
        "patch_sha256": facts.get("patch_sha256", ""),
        "tree_id": facts.get("tree_id", ""),
        "branch": branch(product),
        "title": f"{subject(product)} {req.tag}",
        "body": body(product, req, res, facts.get("integration", "")),
        "merge_method": facts.get("merge_method", "squash"),
        "automerge": bool(facts.get("automerge")) and decision == PUBLISH,
        "legacy_prs": (
            legacy_prs(product, req.repo) if decision in (PUBLISH, REVIEW) else []
        ),
    }
