"""The changed-defaults warning for a checkout on the floating ``recommended`` (or
another family's plain name, ``deployment``), directly or through its org profile's
``extends``.

Plain ``recommended`` means the newest ``recommended@<minor>`` snapshot of the running
product, and plain ``deployment`` the newest ``deployment@<minor>``. There is one
rolling channel (DESIGN §16.D): a snapshot is not something a checkout pins. When an
engine bump moves the family to a newer snapshot, sync (and so ``repo rollout``) prints
each default that changed and the line that keeps the old value, so the bump PR says in
its own log which defaults moved. A value the org profile or the checkout's table sets
is its own, and is left out. Exit codes don't change.

The snapshot the checkout resolved to at ``HEAD`` is the newest one at or below the
product version ``HEAD`` ran: the ``# vX.Y.Z`` comment of ``HEAD``'s caller workflows
(``<owner>/<repo>/.github/workflows/<engine.caller_stem>.yml@<sha> # v<version>``).
Without one (no CI yet) there is nothing to compare, and nothing is printed. Nor is
anything printed when ``HEAD`` ran this product version or a newer one: a snapshot can
ship before the release that bumps the version, so only a running product newer than
``HEAD``'s is a bump that can have moved the defaults.
"""

from __future__ import annotations

import re
import sys
from functools import cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from packaging.version import InvalidVersion, Version

from standards_core.common import config, repo
from standards_core.common.report import EnvError

if TYPE_CHECKING:
    from standards_core.product import Product


def stem_regex(stem: str) -> str:
    """A caller-workflow file stem glob (``kit-*``) as a regular expression."""
    return "".join("[A-Za-z0-9_-]+" if c == "*" else re.escape(c) for c in stem)


@cache
def caller(product: Product) -> re.Pattern[str]:
    """A ``uses:`` of one of the engine's reusable workflows, with its version comment."""
    return re.compile(
        r"/\.github/workflows/"
        + stem_regex(product.engine.caller_stem)
        + r"\.ya?ml@[0-9a-f]{40}[ \t]+#[ \t]*v(?P<ver>\S+)"
    )


def head_version(product: Product, root: Path) -> Version | None:
    """The product version ``HEAD``'s caller workflows name, when they name one."""
    try:
        names = repo.git(
            root, "ls-tree", "--name-only", "HEAD", ".github/workflows/"
        ).split()
    except EnvError:
        return None
    pattern = caller(product)
    for name in sorted(names):
        try:
            text = repo.git(root, "show", f"HEAD:./{name}")
        except EnvError:
            continue
        m = pattern.search(text)
        if m:
            try:
                return Version(m["ver"])
            except InvalidVersion:
                continue
    return None


def _snapshot_version(name: str) -> Version:
    return Version(name.partition("@")[2])


def snapshot_at(
    product: Product, version: Version, family: str = "recommended"
) -> str | None:
    """The ``<family>@<minor>`` that plain ``<family>`` meant in ``version``."""
    names = [n for n in config.builtin_names(product) if n.startswith(f"{family}@")]
    cap = Version(f"{version.major}.{version.minor}")
    older = [n for n in names if _snapshot_version(n) <= cap]
    return max(older, key=_snapshot_version) if older else None


def differences(product: Product, old: str, new: str) -> list[tuple[str, Any, Any]]:
    """``(key, old, new)`` for each value two built-in snapshot files set differently."""
    return config.differences(
        config.load_builtin(product, old), config.load_builtin(product, new)
    )


def changes(product: Product, old: str, new: str) -> list[str]:
    """Each value that differs between two built-in snapshots, as ``key: old → new``."""
    return [f"{k}: {a!r} → {b!r}" for k, a, b in differences(product, old, new)]


def _own(resolved: Any, key: str) -> bool:
    """Whether the org profile or the checkout's table sets ``key`` (or a table above
    it), so a changed default does not reach it."""
    source = resolved.source(key) if resolved is not None else "default"
    return source != "default" and not source.startswith("builtin:")


def _not_newer(product: Product, at_head: Version) -> bool:
    """Whether the running product (``identity.version``) is no newer than ``HEAD``'s."""
    try:
        return at_head >= Version(product.identity.version)
    except InvalidVersion:
        return False


def warn_changed(product: Product, root: Path, plan: Any) -> list[str]:
    """Print (and return) the warning when ``recommended`` (or another family's plain
    name), named by the checkout or its org profile's ``extends``, moved since
    ``HEAD``."""
    resolved = getattr(plan, "resolved", None)
    family = getattr(resolved, "builtin_ref", "") or plan.cfg.get("profile")
    if family not in config.FAMILIES:
        return []
    at_head = head_version(product, root)
    if at_head is None or _not_newer(product, at_head):
        return []
    old = snapshot_at(product, at_head, family)
    new = config.builtin_name(product, family)
    if old is None or old == new:
        return []
    identity = product.identity
    diffs = [d for d in differences(product, old, new) if not _own(resolved, d[0])]
    if not diffs:
        return []
    keep = config.keep_lines(diffs)
    named = (
        f'profile = "{family}"'
        if plan.cfg.get("profile") == family
        else f'the org profile\'s extends = "{family}"'
    )
    lines = [
        f"{named} now resolves to {new} (it was {old} at HEAD); changed defaults:",
        *(f"  {k}: {a!r} → {b!r}" for k, a, b in diffs),
    ]
    if keep:
        lines.append(
            "to keep an old value, set it in the org profile or"
            f" [tool.{identity.table}]:"
        )
        lines += [f"  {line}" for line in keep]
    for line in lines:
        print(f"{identity.name} sync: warning: {line}", file=sys.stderr)
    return lines
