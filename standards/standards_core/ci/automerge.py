"""Applying an auto-merge verdict under the safety rule (DESIGN §8.3).

Auto-merge is only safe where required checks protect the integration branch, and only
works where the repository allows it; a profile may turn ``dependabot.auto-merge`` on
but leave ``repo-policy`` off, so neither can be assumed. Before any ``gh pr merge
--auto`` the branch's rules and classic protection must require every enabled gate's
context (``ci.check_context``). If they don't, or the merge call fails (auto-merge
disabled for the repository, or the PR's head is no longer the ``head_sha`` the verdict
was made for), the PR is labelled ``needs-review`` with a notice naming
``<cli> repo doctor``, and the step still succeeds. Every label is created (``--force``,
idempotent) before it is applied.

GitHub checks ``--match-head-commit`` when auto-merge is enabled, not when it merges,
and leaves auto-merge on when the PR moves (a push by anyone with write access, a
Dependabot group refreshed in place). So every ``needs-review`` label goes through
``label``, which first turns auto-merge off (``disarm``) and raises ``EnvError`` (exit 3)
when it may still be on: a PR labelled ``needs-review`` (a review verdict, ``hold``, a
failed safety rule, a refused ``gh pr merge --auto``) never keeps an auto-merge an
earlier run enabled.

A ``close`` verdict closes the PR with a comment: a nix PR that moves a rollout input
(``close``), or a github-actions PR that moves only engine pins (``close_pins``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from typing import TYPE_CHECKING

from standards_core.ci import labels, notice, verdict
from standards_core.common import github
from standards_core.common.report import ConfigError, EnvError

if TYPE_CHECKING:
    from standards_core.product import Product

_SHA = re.compile(r"[0-9a-f]{40}")


def doctor(product: Product) -> str:
    return (
        f"run `{product.identity.cli} repo doctor` to see which repository settings"
        " it needs"
    )


def ensure_label(product: Product, name: str, repo: str = "") -> None:
    color, description, _module = labels(product)[name]
    args = [
        "label",
        "create",
        name,
        "--color",
        color,
        "--description",
        description,
        "--force",
    ]
    if repo:
        args += ["--repo", repo]
    github.cli(*args)


def disarm(pr_url: str) -> None:
    """Turn off the PR's auto-merge; an ``EnvError`` when it may still be on.

    ``gh pr merge --disable-auto`` runs whatever the PR's state; when it fails, the PR
    is read back, and only a read that says auto-merge is off lets the step go on."""
    res = github.cli("pr", "merge", "--disable-auto", pr_url)
    if res.code == 0:
        return
    state = github.cli("pr", "view", pr_url, "--json", "autoMergeRequest")
    try:
        off = (
            state.code == 0 and json.loads(state.stdout).get("autoMergeRequest") is None
        )
    except (json.JSONDecodeError, AttributeError):
        off = False
    if not off:
        raise EnvError(
            f"could not turn off auto-merge on {pr_url}: {res.stderr.strip()}"
        )


def label(product: Product, pr_url: str, name: str, repo: str = "") -> None:
    """Apply ``name``; ``needs-review`` turns auto-merge off first (``disarm``), or
    raises."""
    if name == "needs-review":
        disarm(pr_url)
    ensure_label(product, name, repo)
    res = github.cli("pr", "edit", pr_url, "--add-label", name)
    if res.code != 0:
        notice(f"could not label {pr_url} {name}: {res.stderr.strip()}")


def auto_merge_enabled(pr_url: str) -> bool:
    """Whether the PR already has auto-merge on, so a job that runs again (a weekly
    relock) leaves it as it is rather than asking twice."""
    res = github.cli("pr", "view", pr_url, "--json", "autoMergeRequest")
    if res.code != 0 or not res.stdout.strip():
        return False
    try:
        return bool(json.loads(res.stdout).get("autoMergeRequest"))
    except (json.JSONDecodeError, AttributeError):
        return False


def hold(product: Product, pr_url: str, repo: str = "", reason: str = "") -> str:
    """Leave the PR to a person: auto-merge off, then the ``needs-review`` label
    (``label``); ``reason`` is printed as a notice. Returns ``needs-review``."""
    label(product, pr_url, "needs-review", repo)
    if reason:
        notice(reason)
    print(f"labelled {pr_url} needs-review")
    return "needs-review"


def enable(
    product: Product,
    pr_url: str,
    repo: str,
    integration: str,
    gates: Sequence[str],
    merge_method: str,
    head_sha: str = "",
) -> str:
    """``gh pr merge --auto`` when the gates protect ``integration``; else label
    ``needs-review``. With ``head_sha`` (the head the verdict was made for), auto-merge
    is enabled only while that commit is the head (``--match-head-commit``, checked at
    enable time, not at the merge). Returns ``merging`` or ``needs-review``."""
    if head_sha and not _SHA.fullmatch(head_sha):
        raise ConfigError(f"--head-sha must be a full commit SHA, not {head_sha!r}")
    if not github.gates_protected(product, repo, integration, gates):
        label(product, pr_url, "needs-review", repo)
        contexts = ", ".join(github.gate_contexts(product, gates)) or "(no gates)"
        notice(
            f"not enabling auto-merge: {integration} does not require every enabled"
            f" gate ({contexts}); labelled needs-review. {doctor(product)}"
        )
        return "needs-review"
    if auto_merge_enabled(pr_url):
        print(f"auto-merge is already enabled on {pr_url}")
        return "merging"
    match = ["--match-head-commit", head_sha] if head_sha else []
    res = github.cli("pr", "merge", "--auto", f"--{merge_method}", *match, pr_url)
    if res.code != 0:
        label(product, pr_url, "needs-review", repo)
        notice(
            f"`gh pr merge --auto` failed ({res.stderr.strip()}); labelled"
            f" needs-review. {doctor(product)}"
        )
        return "needs-review"
    print(f"auto-merge enabled ({merge_method}) on {pr_url}")
    return "merging"


def close(product: Product, pr_url: str, moved: Sequence[str]) -> None:
    cli = product.identity.cli
    what = " and ".join(moved) or " or ".join(product.rollout_inputs)
    body = (
        f"{what} moves through `{cli} repo rollout` (or a manual `nix flake update`"
        f" and `{product.identity.sync_command}` commit): its bump can rewrite"
        " workflow files, which this workflow cannot push. Closing."
    )
    github.cli("pr", "comment", pr_url, "--body", body)
    github.cli("pr", "close", pr_url)
    print(f"closed {pr_url}: {what} moves through {cli} repo rollout")


def close_pins(product: Product, pr_url: str, pins: Sequence[str]) -> None:
    """Close a github-actions PR that moves only engine pins (the engine repository or
    a reusable workflow under it): the engine moves through its release rollout, which
    moves ``flake.lock``, the pins and the rendered files together."""
    cli = product.identity.cli
    engine = product.engine.flake_input
    what = ", ".join(pins) or f"{engine}'s reusable workflows"
    check = (
        f"`{product.ci.contexts[0][0]}`'s sync check"
        if product.ci.contexts
        else "the sync check"
    )
    body = (
        f"This PR moves only {engine} pins ({what}). {engine} moves through its release"
        f" rollout (`{cli} repo rollout`), which moves flake.lock, the pins and the"
        f" rendered files together; a pin edited on its own never passes {check}."
        " Closing."
    )
    github.cli("pr", "comment", pr_url, "--body", body)
    github.cli("pr", "close", pr_url)
    print(f"closed {pr_url}: {engine} pins move through {cli} repo rollout")


def apply(
    product: Product,
    decision: str,
    *,
    pr_url: str,
    repo: str,
    integration: str,
    gates: Sequence[str],
    merge_method: str,
    head_sha: str = "",
    relock_state: str = "",
    moved: Sequence[str] | None = None,
    ecosystem: str = "",
    locks: str | None = None,
) -> str:
    """Act on ``decision`` (a ``verdict`` value); returns what was done. ``moved`` names
    the rollout inputs a nix PR moves, or the engine pins a github-actions PR moves;
    ``locks`` is ``ci verify-relock``'s decision for an empty relock (``nix_verdict``)."""
    if decision == verdict.RELOCK:
        decision = verdict.nix_verdict(relock_state, locks)
        if decision == "wait":
            # Not disarmed here: relock-push runs beside this job and may already have
            # enabled auto-merge on the relock it pushed.
            print("nix: relock-push enables auto-merge after it pushes the relock")
            return "wait"
    if decision == verdict.CLOSE:
        if ecosystem == "github_actions":
            close_pins(product, pr_url, moved or [])
        else:
            close(product, pr_url, moved or [])
        return "closed"
    if decision == verdict.AUTO:
        return enable(product, pr_url, repo, integration, gates, merge_method, head_sha)
    return hold(product, pr_url, repo)
