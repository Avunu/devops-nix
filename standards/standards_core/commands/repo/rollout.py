"""``<cli> repo rollout``: move repositories to an engine release or an org profile
release (DESIGN §7.2).

The one path by which an engine (or org profile) release reaches a checkout with CI
callers: the bump rewrites the caller workflows' ``uses:`` SHAs, which a
``GITHUB_TOKEN`` can't push, so it runs locally with the user's ``gh`` token (scope
``workflow``). For each repository, in a temporary clone of its integration branch, and
of each further branch of its fleet entry that is one too (a repository that supports
two versions, ``targets.lines``)::

    nix flake update <engine input>             # with --to
    nix flake update standards-profile          # with --profile-to (the ref in `profile` set first)
    <the product's rollout steps>               # its relock, say
    nix run --no-pure-eval .#<init app> -- --sync

With ``--to``, the product's ``sync.rollout_prepare`` edits the clone first (a flake
that follows a branch that no longer moves, say). The ``nix`` commands run the
repository's own code, so they get an environment without ``GH_TOKEN``,
``GITHUB_TOKEN`` or any other ``*_TOKEN``, ``*_KEY``, ``*_SECRET`` or ``*_PASSWORD``
variable (nor ``SSH_AUTH_SOCK``), and ``GH_CONFIG_DIR`` points at an empty directory:
``gh``'s stored login is not theirs to use. git runs none of the clone's hooks after
them.

By hand, the result is a commit ``chore(deps): <engine input> vX.Y.Z`` (or
``chore(deps): standards profile <short rev>``, or both in one subject) on the one
branch ``standards/<engine input>`` (``standards/profile-<short rev>`` for a profile
alone; ``standards/<branch>/...`` for a further version's), pushed with ``--force-with-lease`` to the head it saw, a pull request against
the integration branch (edited when it is open already), the old per-release
``standards/<engine input>-v*`` pull requests closed, and, unless ``--no-auto-merge``,
auto-merge under the safety rule (``<cli> ci enable-automerge``): only when the
integration branch requires every enabled gate, else the label ``needs-review``. A
branch that has a commit by anyone but the rollout (a ``chore(deps): <engine input>``
commit by you, or by the bot the engine's rollout workflow commits as: its ``env.BOT``,
read from the locked engine repository at ``--to``, ``engine.rollout_workflow``; a clean
merge of the integration branch, as ``<cli> ci update-branches`` makes, is neither the
rollout's nor another author's: it adds nothing of its own) is left alone, with a
comment on its pull request, while that pull request is open or no pull
request holds those commits. Once its latest pull request is merged or closed and the
branch is still that pull request's head, the branch is stale and the next rollout
replaces it. An auto-merge an earlier run enabled is turned off before the push (GitHub
keeps it on across one), and auto-merge is enabled only for the commit pushed (``gh pr
merge --match-head-commit``); with ``--no-auto-merge``, or when the safety rule fails,
it stays off. A repository whose ``profile`` is a built-in is skipped by
``--profile-to``. ``--dry-run`` prints each repository's plan and runs nothing.

``--emit-patch DIR`` (with one ``--repo``, ``--to`` and ``--base <sha>``) is the plan
job of an engine's release-driven rollout workflow: it checks out exactly ``--base``,
which must be on the integration branch (``--integration``, for a repository with one
per version: it must name itself there), runs the commands above (``nix`` with no
token, key or ``gh`` login in its environment, and git with no hook of the clone),
stages everything and writes ``DIR/patch`` (``git diff --cached --binary --full-index
<base>``) and ``DIR/meta.json`` (``repo``, ``integration``, ``base_sha``, ``tag``,
``tag_sha``, ``state``, ``tools_version``). ``state`` is ``patch``, ``noop`` (an empty
patch) or ``superseded``: the engine's release branch has moved past ``--to``, so a
later release's run moves the repository instead, and nothing else is written. It
commits, pushes and writes nothing on GitHub. With ``--tag-sha <sha>`` (a plan that
holds no token) it reads nothing from GitHub either: ``--to``'s commit is that SHA, and
a lock at any other commit after the update is ``superseded``. The publish job never
takes ``state`` on trust, and checks the patch with ``<cli> ci verify-rollout-patch``.

``--to`` names the release the bump must reach: after the engine's ``nix flake update``
the locked revision must be that tag's commit (the release branch the checkout tracks
is fast-forwarded to each tag), else the repository fails and nothing is pushed. Exit 0
when every repository was rolled out or had nothing to do, 1 when one failed, 2 for a
usage error.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

from standards_core.ci import rolloutpatch
from standards_core.commands import help_text
from standards_core.commands.repo import targets
from standards_core.common import flakelock, github, pyproject, repoconfig
from standards_core.common.config import ORG_PROFILE_PREFIXES, per_major_line
from standards_core.common.report import (
    CLEAN,
    DRIFT,
    ConfigError,
    EnvError,
    StandardsError,
)

if TYPE_CHECKING:
    from standards_core.common.repoconfig import RepoConfig
    from standards_core.product import Product

_VERSION = re.compile(r"^v\d+\.\d+\.\d+$")
_SHA = re.compile(r"^[0-9a-f]{40}$")
_BRANCH = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._/-]*")
_BOT = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\[bot\]")
_HEADER = re.compile(r"^\s*\[")

# The environment the repository's own code (its flake, the rollout steps, sync) never
# sees.
_SECRET_SUFFIXES = ("_TOKEN", "_KEY", "_SECRET", "_PASSWORD")
_SECRET_NAMES = frozenset(
    {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN", "SSH_AUTH_SOCK"}
)
# After that code ran in a clone, git there runs none of its hooks or fsmonitor.
_GIT_SAFE = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false")
_empty_config: str | None = None


def scrubbed_env() -> dict[str, str]:
    """``os.environ`` without tokens or keys, and with ``gh`` pointed at an empty
    configuration directory: ``gh``'s stored login is not the repository's code's."""
    global _empty_config
    if _empty_config is None or not os.path.isdir(_empty_config):
        _empty_config = tempfile.mkdtemp(prefix="standards-gh-empty-")
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() not in _SECRET_NAMES and not k.upper().endswith(_SECRET_SUFFIXES)
    }
    env["GH_CONFIG_DIR"] = _empty_config
    return env


def _cleanup_env() -> None:
    global _empty_config
    if _empty_config:
        shutil.rmtree(_empty_config, ignore_errors=True)
        _empty_config = None


def git_safe(*args: str) -> list[str]:
    """``git`` with no hook or fsmonitor of the clone: for a clone the repository's
    code has run in."""
    return ["git", *_GIT_SAFE, *args]


def sh(cmd: list[str], cwd: Path, *, scrub: bool | None = None) -> str:
    """Run ``cmd`` in ``cwd``; a failure is an ``EnvError`` naming it. Tests replace
    it.

    ``scrub`` (default: for ``nix``, the commands that run the repository's code) runs
    it with ``scrubbed_env()``."""
    if scrub is None:
        scrub = cmd[:1] == ["nix"]
    env = scrubbed_env() if scrub else None
    try:
        proc = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True, check=False, env=env
        )
    except FileNotFoundError as e:
        raise EnvError(f"{cmd[0]} is not on PATH") from e
    if proc.returncode != 0:
        raise EnvError(f"{' '.join(cmd)}: {proc.stderr.strip()[-2000:]}")
    return proc.stdout


def staged_patch(root: Path, base: str) -> bytes:
    """``git diff --cached --binary --full-index <base>`` in ``root``, bytes."""
    cmd = git_safe("diff", "--cached", "--binary", "--full-index", base)
    try:
        proc = subprocess.run(
            cmd, cwd=root, capture_output=True, check=False, env=scrubbed_env()
        )
    except FileNotFoundError as e:
        raise EnvError("git is not on PATH") from e
    if proc.returncode != 0:
        stderr = proc.stderr.decode(errors="replace").strip()
        raise EnvError(f"git diff --cached: {stderr}")
    return proc.stdout


def set_profile_ref(product: Product, path: Path, ref: str) -> bool:
    """Point ``[tool.<table>] profile`` in the config file at ``path`` to ``ref``
    (``latest`` keeps the current ref). Only that table's ``profile`` line changes."""
    if ref == "latest":
        return False
    lines = path.read_text().splitlines(keepends=True)
    header = re.compile(
        r"^\s*\[\s*tool\.\"?" + re.escape(product.identity.table) + r"\"?\s*\]"
    )
    key = re.compile(r'^(\s*profile\s*=\s*)"[^"]*"')
    inside = False
    for i, line in enumerate(lines):
        if _HEADER.match(line):
            inside = bool(header.match(line))
            continue
        if inside:
            m = key.match(line)
            if m:
                new = key.sub(lambda m: f'{m[1]}"{ref}"', line, count=1)
                if new == line:
                    return False
                lines[i] = new
                path.write_text("".join(lines))
                return True
    return False


def locked_engine(product: Product, root: Path) -> dict:
    """The lock's engine node's ``locked`` table, or ``{}``."""
    lock = flakelock.load(root / "flake.lock")
    found = flakelock.node_at(lock, [product.engine.flake_input])
    locked = found[1].get("locked") if found else None
    return locked if isinstance(locked, dict) else {}


def tag_sha(locked: dict, to: str) -> str | None:
    """The commit of release ``to`` in the repository ``locked`` names."""
    owner, repo = locked.get("owner"), locked.get("repo")
    tag = github.get_or_none(f"repos/{owner}/{repo}/commits/{to}") or {}
    return tag.get("sha")


def moved_past(locked: dict, sha: str) -> bool:
    """Whether the locked revision descends from ``sha``: the release branch moved
    past it."""
    rev = locked.get("rev")
    if not rev or not sha:
        return False
    owner, repo = locked.get("owner"), locked.get("repo")
    cmp = github.get_or_none(f"repos/{owner}/{repo}/compare/{sha}...{rev}") or {}
    return cmp.get("status") == "ahead"


def check_reached(product: Product, root: Path, to: str) -> None:
    """The lock's engine revision is ``to``'s commit."""
    name = product.engine.flake_input
    locked = locked_engine(product, root)
    sha = tag_sha(locked, to)
    if not sha or sha != locked.get("rev"):
        raise EnvError(
            f"flake.lock locks {name} {str(locked.get('rev'))[:12]}, not {to}"
            f" ({str(sha)[:12]}): its release branch has not reached that release"
        )


def _org_profile(rc: RepoConfig) -> bool:
    return rc.resolved.profile.get("source", "builtin").startswith(ORG_PROFILE_PREFIXES)


def plan(
    product: Product, rc: RepoConfig, to: str | None, profile_to: str | None
) -> tuple[list[list[str]], str, str]:
    """The commands, the commit subject and the branch (``standards/<branch>``) for one
    checkout."""
    engine = product.engine
    cmds: list[list[str]] = []
    subjects = []
    branch = ""
    if to:
        cmds.append(["nix", "flake", "update", engine.flake_input])
        subjects.append(f"{engine.flake_input} {to}")
        branch = rolloutpatch.branch(product).removeprefix("standards/")
    if profile_to and _org_profile(rc):
        cmds.append(["nix", "flake", "update", flakelock.PROFILE_INPUT])
    cmds += [list(step) for step in product.sync.rollout_steps]
    cmds.append(
        ["nix", "run", "--no-pure-eval", f".#{engine.init_app}", "--", "--sync"]
    )
    return cmds, "; ".join(subjects), branch


# --- --emit-patch (the rollout workflow's plan job) -----------------------------------


def _meta(out: Path, meta: dict) -> None:
    (out / "meta.json").write_text(json.dumps(meta, indent=2) + "\n")


def emit_patch(product: Product, r: str, args: argparse.Namespace) -> str:
    """The plan of one repository at exactly ``--base``: ``DIR/patch`` and
    ``DIR/meta.json``; nothing is committed, pushed or written on GitHub."""
    engine = product.engine.flake_input
    out = Path(args.emit_patch)
    out.mkdir(parents=True, exist_ok=True)
    root = targets.clone(product, r, depth=None)
    if root is None:
        raise EnvError(f"{r}: could not clone")
    table = f"[tool.{product.identity.table}]"
    try:
        rc = repoconfig.load(product, root)
    except ConfigError as e:
        raise ConfigError(f"{r}: no {table} on its default branch: {e}") from e
    integration = args.integration or rc.integration
    remote = f"refs/remotes/origin/{integration}"
    sh(git_safe("fetch", "-q", "origin", f"+refs/heads/{integration}:{remote}"), root)
    try:
        sh(git_safe("merge-base", "--is-ancestor", args.base, remote), root)
    except EnvError as e:
        raise EnvError(f"{r}: --base {args.base[:12]} is not on {integration}") from e
    sh(git_safe("checkout", "-q", "--detach", args.base), root)
    rc = repoconfig.load(product, root)
    if rc.integration != integration:
        raise EnvError(
            f"{r}: at {args.base[:12]} the integration branch is {rc.integration},"
            f" not {integration}"
        )
    meta = {
        "repo": r,
        "integration": integration,
        "base_sha": args.base,
        "tag": args.to,
        "tag_sha": "",
        "state": "",
        "tools_version": product.identity.version,
    }
    product.sync.rollout_prepare(root, rc, True)
    cmds, _subject, _branch = plan(product, rc, args.to, None)
    for c in cmds:
        sh(c, root, scrub=True)
        if c != ["nix", "flake", "update", engine]:
            continue
        locked = locked_engine(product, root)
        if args.tag_sha:
            # The workflow gives the tag's commit and no token: the release branch at
            # anything else moved past the tag (its resolve job took the tag from the
            # branch's head), which the publish job checks itself.
            meta["tag_sha"] = args.tag_sha
            if locked.get("rev") != args.tag_sha:
                meta["state"] = "superseded"
                _meta(out, meta)
                return f"{r}: superseded, {engine}'s release branch is not at {args.to}"
            continue
        meta["tag_sha"] = tag_sha(locked, args.to) or ""
        if meta["tag_sha"] != locked.get("rev"):
            if moved_past(locked, meta["tag_sha"]):
                meta["state"] = "superseded"
                _meta(out, meta)
                return f"{r}: superseded, {engine}'s release branch is past {args.to}"
            check_reached(product, root, args.to)
    sh(git_safe("add", "-A"), root, scrub=True)
    patch = staged_patch(root, args.base)
    (out / "patch").write_bytes(patch)
    meta["state"] = "patch" if patch else "noop"
    _meta(out, meta)
    return f"{r}: {meta['state']} ({len(patch)} bytes) in {out}"


# --- by hand ---------------------------------------------------------------------------


def rollout_bot(product: Product, locked: dict, ref: str) -> str:
    """The bot the engine's rollout workflow commits as (its ``env.BOT``, a ``[bot]``
    login) in the repository ``locked`` names, at ``ref``; "" when the product names no
    workflow or it cannot be read, so that only your own commits count as the
    rollout's."""
    import yaml

    workflow_path = product.engine.rollout_workflow
    if not workflow_path:
        return ""
    owner, repo = locked.get("owner"), locked.get("repo")
    endpoint = f"repos/{owner}/{repo}/contents/{workflow_path}?ref={ref}"
    try:
        doc = github.get_or_none(endpoint) or {}
        workflow = yaml.safe_load(base64.b64decode(doc.get("content", "")).decode())
    except (github.GitHubError, ValueError, UnicodeDecodeError, yaml.YAMLError):
        return ""
    env = workflow.get("env") if isinstance(workflow, dict) else None
    bot = env.get("BOT") if isinstance(env, dict) else None
    return bot if isinstance(bot, str) and _BOT.fullmatch(bot) else ""


def remote_head(root: Path, head: str) -> str:
    """The SHA ``origin``'s ``head`` branch points at, or "" when there is none."""
    out = sh(git_safe("ls-remote", "origin", f"refs/heads/{head}"), root)
    return out.split()[0] if out.strip() else ""


def clean_integration_merge(
    root: Path, tree: str, parents: list[str], integration: str
) -> bool:
    """Whether a commit of ``tree`` with ``parents`` is a clean merge of the
    integration branch into the branch (what ``<cli> ci update-branches`` commits): two
    parents, the second an ancestor of ``origin/<integration>``, and ``tree`` exactly
    what ``git merge-tree --write-tree`` makes of the two parents, with no conflict.
    Such a merge adds nothing the integration branch and the first parent lack, so a
    rollout may replace it whoever made it. Anything else is ``False``: a conflict
    resolved or an edit made in the merge, another branch merged, an octopus, and a git
    without ``merge-tree --write-tree`` (before 2.38)."""
    if len(parents) != 2:
        return False
    first, second = parents
    try:
        sh(
            git_safe("merge-base", "--is-ancestor", second, f"origin/{integration}"),
            root,
        )
        merged = sh(git_safe("merge-tree", "--write-tree", first, second), root)
    except EnvError:
        return False
    return merged.split()[:1] == [tree]


def foreign_commits(
    product: Product, root: Path, head: str, integration: str, own_email: str, bot: str
) -> list[str]:
    """The authors and committers of the commits on ``origin``'s ``head`` that the
    integration branch lacks, other than the rollout's: a ``chore(deps): <engine>``
    commit both authored and committed by exactly ``bot`` (``rollout_bot``) or by
    ``own_email`` (this command run by hand). Any other bot's commit is foreign,
    whatever its subject, and so is a rollout commit someone else amended or rebased
    (its committer). A clean merge of the integration branch into ``head``
    (``clean_integration_merge``) is not foreign, whoever made it: an app's
    update-branches job keeps an open rollout pull request current that way."""

    def own(name: str, email: str) -> bool:
        return (bool(bot) and name == bot) or (bool(own_email) and email == own_email)

    ref = f"refs/remotes/origin/{head}"
    sh(git_safe("fetch", "-q", "origin", f"+refs/heads/{head}:{ref}"), root)
    fmt = "--format=%T%x1f%P%x1f%an%x1f%ae%x1f%cn%x1f%ce%x1f%s"
    log = sh(git_safe("log", fmt, ref, "--not", f"origin/{integration}"), root)
    out: list[str] = []
    for line in log.splitlines():
        fields = [*line.split("\x1f"), "", "", "", "", "", "", ""][:7]
        tree, parents, name, email, cname, cemail, subject = fields
        if (
            own(name, email)
            and own(cname, cemail)
            and subject.startswith(rolloutpatch.subject(product))
        ):
            continue
        if clean_integration_merge(root, tree, parents.split(), integration):
            continue
        out += [who for who in dict.fromkeys((name, cname)) if who not in out]
    return out


def open_pr(r: str, head: str) -> dict | None:
    owner = r.split("/", 1)[0]
    pulls = github.get(f"repos/{r}/pulls?state=open&head={owner}:{head}") or []
    return pulls[0] if pulls else None


def stale(r: str, head: str, observed: str) -> bool:
    """Whether ``head`` (at ``observed``) is what its latest pull request, now merged
    or closed, left behind: no open pull request holds its commits, so a rollout may
    replace it."""
    owner = r.split("/", 1)[0]
    query = f"state=all&head={owner}:{head}&sort=created&direction=desc&per_page=1"
    pulls = github.get_or_none(f"repos/{r}/pulls?{query}") or []
    pr = pulls[0] if pulls else None
    return (
        bool(pr)
        and pr.get("state") == "closed"
        and (pr.get("head") or {}).get("sha") == observed
    )


def close_legacy(product: Product, r: str, url: str) -> list[int]:
    """Close the open ``standards/<engine>-v*`` pull requests ``url`` replaces."""
    prefix = rolloutpatch.legacy_prefix(product)
    branch = rolloutpatch.branch(product)
    engine = product.engine.flake_input
    closed = []
    pulls = github.get(f"repos/{r}/pulls?state=open&per_page=100", paginate=True)
    for pr in pulls or []:
        ref = str((pr.get("head") or {}).get("ref", ""))
        if not ref.startswith(prefix):
            continue
        res = github.cli(
            "pr",
            "close",
            str(pr["number"]),
            "-R",
            r,
            "--comment",
            f"Superseded by {url}: {engine} releases now move on the one branch"
            f" `{branch}`.",
        )
        if res.code == 0:
            closed.append(int(pr["number"]))
    return closed


def _own_email(root: Path) -> str:
    """The email this run commits as (``git var GIT_AUTHOR_IDENT``), or ""."""
    try:
        ident = sh(git_safe("var", "GIT_AUTHOR_IDENT"), root)
    except EnvError:
        return ""
    m = re.search(r"<([^<>]*)>", ident)
    return m[1] if m else ""


def _heads(integration: str, further: bool) -> str:
    """What the rollout's branches start with: ``standards/``, and for a further
    version's branch ``standards/<it>/``, so each version has a pull request of its own.
    The version is not last: a ruleset on ``*.0`` must not take the name for a series."""
    return f"standards/{integration}/" if further else "standards/"


def _dry_run(
    product: Product,
    r: str,
    rc: RepoConfig,
    root: Path,
    args: argparse.Namespace,
    cmds: list[list[str]],
    subject: str,
    branch: str,
    method: str,
    further: bool = False,
) -> str:
    integration = rc.integration
    where = _heads(integration, further)
    lines = [f"{r} ({integration}):"]
    if args.to:
        lines += [f"  {line}" for line in product.sync.rollout_prepare(root, rc, False)]
    if args.profile_to and args.profile_to != "latest" and _org_profile(rc):
        lines.append(f"  set profile = {args.profile_to!r}")
    lines += [f"  {' '.join(c)}" for c in cmds]
    lines.append(
        f"  commit 'chore(deps): {subject or 'standards profile <rev>'}' on"
        f" {where}{branch or 'profile-<rev>'}"
    )
    lines.append("  git push --force-with-lease (not over another author's commits)")
    lines.append(f"  gh pr create --base {integration} (or edit the open one)")
    if args.to and not further:
        lines.append(
            f"  close the open {rolloutpatch.legacy_prefix(product)}* pull requests"
        )
    if not args.no_auto_merge:
        lines.append(
            f"  auto-merge ({method}) when {integration} requires every gate, else"
            " label needs-review"
        )
    return "\n".join(lines)


def _paused(
    product: Product,
    r: str,
    root: Path,
    rc: RepoConfig,
    head: str,
    observed: str,
    subject: str,
    to: str | None,
) -> str | None:
    """Why the rollout leaves ``head`` alone (another author's commits on it), or
    ``None``."""
    cli = product.identity.cli
    bot = rollout_bot(product, locked_engine(product, root), to) if to else ""
    others = foreign_commits(product, root, head, rc.integration, _own_email(root), bot)
    if others and stale(r, head, observed):
        print(
            f"{r}: {head} has commits by {', '.join(others)}, but its pull request is"
            " closed: replacing it",
            file=sys.stderr,
        )
        return None
    if not others:
        return None
    pr = open_pr(r, head)
    if pr:
        github.cli(
            "pr",
            "comment",
            str(pr["number"]),
            "-R",
            r,
            "--body",
            f"`{cli} repo rollout` did not update `{head}` to {subject}: it has"
            f" commits by {', '.join(others)}. Merge or close this pull request and"
            " the next rollout replaces the branch.",
        )
    return f"{r}: skipped, {head} has commits by {', '.join(others)}"


def rollout_one(
    product: Product,
    r: str,
    args: argparse.Namespace,
    line: str = "",
    further: bool = False,
) -> str:
    """Roll one repository out: its integration branch, or ``line``, a listed branch
    that is one (``targets.lines``), ``further`` when it is not the main one."""
    from standards_core.ci import automerge

    cli = product.identity.cli
    root = targets.clone(product, r, depth=None)
    if root is None:
        raise EnvError(f"{r}: could not clone")
    try:
        rc = repoconfig.load(product, root)
    except ConfigError:
        if not line:
            return f"{r}: skipped, no [tool.{product.identity.table}]"
        rc = None
    integration = line or (rc.integration if rc else "")
    if rc is None or targets.clone_branch(root) != integration:
        sh(["git", "fetch", "-q", "origin", integration], root)
        sh(["git", "checkout", "-q", "-B", integration, f"origin/{integration}"], root)
        rc = repoconfig.load(product, root)
    org = _org_profile(rc)
    if args.profile_to and not args.to and not org:
        return f"{r}: skipped, its profile is the built-in {rc.cfg.get('profile')!r}"
    cmds, subject, branch = plan(product, rc, args.to, args.profile_to)
    method = (rc.cfg.get("repo-policy", {}).get("merge-methods") or ["squash"])[0]
    if args.dry_run:
        return _dry_run(
            product, r, rc, root, args, cmds, subject, branch, method, further
        )
    if args.profile_to:
        set_profile_ref(product, pyproject.config_path(product, root), args.profile_to)
    if args.to:
        product.sync.rollout_prepare(root, rc, True)
    for c in cmds:
        sh(c, root, scrub=True)
        if args.to and c == ["nix", "flake", "update", product.engine.flake_input]:
            check_reached(product, root, args.to)
    if args.profile_to and org:
        lock = flakelock.load(root / "flake.lock")
        rev = (flakelock.locked_rev(product, lock, flakelock.PROFILE_INPUT) or "")[:7]
        subject = "; ".join(s for s in (subject, f"standards profile {rev}") if s)
        branch = branch or f"profile-{rev}"
    if not sh(git_safe("status", "--porcelain"), root).strip():
        return f"{r}: already current"
    head = f"{_heads(integration, further)}{branch}"
    observed = remote_head(root, head)
    if observed:
        paused = _paused(product, r, root, rc, head, observed, subject, args.to)
        if paused:
            return paused
    sh(git_safe("checkout", "-q", "-B", head), root)
    sh(git_safe("add", "-A"), root)
    sh(git_safe("commit", "-q", "-m", f"chore(deps): {subject}"), root)
    pushed = sh(git_safe("rev-parse", "HEAD"), root).strip()
    # GitHub keeps an earlier run's auto-merge on across this push: off first, so the
    # new head starts without it until enable() arms it for this commit
    # (--match-head-commit). disarm raises when auto-merge may still be on.
    earlier = open_pr(r, head)
    if earlier and earlier.get("html_url"):
        automerge.disarm(str(earlier["html_url"]))
    lease = f"--force-with-lease=refs/heads/{head}:{observed}"
    sh(git_safe("push", "-q", lease, "origin", f"HEAD:refs/heads/{head}"), root)
    title = f"chore(deps): {subject}"
    body = f"Rolled out with `{cli} repo rollout`.\n\n{subject}"
    pr = open_pr(r, head)
    if pr:
        url = str(pr.get("html_url") or "")
        github.cli(
            "pr", "edit", str(pr["number"]), "-R", r, "--title", title, "--body", body
        )
    else:
        res = github.cli(
            "pr",
            "create",
            "-R",
            r,
            "--base",
            integration,
            "--head",
            head,
            "--title",
            title,
            "--body",
            body,
        )
        if res.code != 0:
            raise EnvError(f"{r}: gh pr create: {res.stderr.strip()}")
        url = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
    if args.to and url and not further:
        closed = close_legacy(product, r, url)
        if closed:
            print(
                f"{r}: closed {', '.join(f'#{n}' for n in closed)}"
                f" ({rolloutpatch.legacy_prefix(product)}*)",
                file=sys.stderr,
            )
    if not args.no_auto_merge and url:
        automerge.enable(
            product, url, r, integration, rc.gates, method, head_sha=pushed
        )
    elif url:
        automerge.disarm(url)
    return f"{r}: {url or head}"


def run(args: argparse.Namespace) -> int:
    product: Product = args.product
    if not args.to and not args.profile_to:
        raise ConfigError("give --to vX.Y.Z, --profile-to <ref>|latest, or both")
    if args.to and not _VERSION.match(args.to):
        raise ConfigError(f"--to takes a release tag vX.Y.Z, not {args.to!r}")
    if args.emit_patch or args.base:
        if not args.emit_patch or not args.base or not args.to:
            raise ConfigError(
                "--emit-patch needs --to vX.Y.Z and --base <sha>, and --base needs"
                " --emit-patch"
            )
        if not _SHA.match(args.base):
            raise ConfigError(f"--base takes a full commit SHA, not {args.base!r}")
        if args.profile_to or args.all or len(args.repo or []) != 1 or args.dry_run:
            raise ConfigError(
                "--emit-patch takes one --repo, and no --profile-to, --all or --dry-run"
            )
    if args.integration and (
        not args.emit_patch or not _BRANCH.fullmatch(args.integration)
    ):
        raise ConfigError(
            "--integration takes a branch name, with --emit-patch: not"
            f" {args.integration!r}"
        )
    if args.tag_sha and (not args.emit_patch or not _SHA.match(args.tag_sha)):
        raise ConfigError(
            f"--tag-sha takes a full commit SHA, with --emit-patch: not {args.tag_sha!r}"
        )
    if args.profile_to:
        line = per_major_line(args.profile_to, "--profile-to")
        if line:
            print(
                f"{product.identity.cli} repo rollout: warning: {line}", file=sys.stderr
            )
    pairs, _fleet = targets.entries(product, args.repo or [], args.all, args.fleet)
    code = CLEAN
    try:
        for r, entry in pairs:
            try:
                if args.emit_patch:
                    print(emit_patch(product, r, args))
                    continue
                found = targets.lines(product, r, entry) or [""]
            except StandardsError as e:
                code = DRIFT
                print(f"{product.identity.cli} repo rollout: {r}: {e}", file=sys.stderr)
                continue
            for line in found:
                try:
                    print(rollout_one(product, r, args, line, line != found[0]))
                except StandardsError as e:
                    code = DRIFT
                    where = f"{r} ({line})" if line else r
                    print(
                        f"{product.identity.cli} repo rollout: {where}: {e}",
                        file=sys.stderr,
                    )
    finally:
        targets.cleanup()
        _cleanup_env()
    return code


def register(sub: argparse._SubParsersAction, product: Product) -> None:
    p = sub.add_parser(
        "rollout",
        help=(
            f"move repositories to a {product.engine.flake_input} or org profile"
            " release (needs nix and a gh token with `workflow`)"
        ),
        description=help_text(product, "repo rollout", __doc__ or ""),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    def add(flag: str, default_help: str | None, **kwargs: Any) -> None:
        p.add_argument(
            flag,
            help=help_text(product, f"repo rollout {flag}", default_help),
            **kwargs,
        )

    add("--to", None, metavar="vX.Y.Z")
    add("--profile-to", None, metavar="<ref>|latest")
    add("--repo", None, action="append", metavar="owner/repo")
    add("--all", None, action="store_true")
    add("--fleet", None)
    add("--no-auto-merge", None, action="store_true")
    add("--dry-run", None, action="store_true")
    add(
        "--emit-patch",
        "the rollout workflow's plan: write DIR/patch and DIR/meta.json, push nothing"
        " (needs --base, --to)",
        metavar="DIR",
    )
    add(
        "--base", "with --emit-patch: the integration head to start from", metavar="SHA"
    )
    add(
        "--integration",
        "with --emit-patch: the integration branch --base is on, for a repository with"
        " one per version (default: the one its default branch names)",
        metavar="BRANCH",
    )
    add(
        "--tag-sha",
        "with --emit-patch: --to's commit, so the plan reads nothing from GitHub",
        metavar="SHA",
    )
    p.set_defaults(func=run)
