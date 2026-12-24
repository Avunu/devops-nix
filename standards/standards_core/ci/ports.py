"""Ports: a merged pull request carried to the next supported version (DESIGN §8.6).

A repository that supports several versions has one *line* per version, each with its own
integration branch. The checkout of each line names where its merged pull requests go next
(``[tool.<product>.ports] to``), so a change moves one line at a time and each hop
inherits the adaptations of the one before.

- ``plan`` (``ci port-plan``): the target branches of one merged pull request, and why
  each other one is left out. It only reads.
- ``finish`` (``ci port-finish``): after the cherry-pick action opened the pull requests,
  labels the conflicted drafts ``port-needs-work`` and turns auto-merge on for the clean
  ones, under the auto-merge safety rule (``automerge.enable``), never the action's own
  switch: where no check is required, that would merge at once.
- ``status`` (``ci port-status``): when CI finished on a port's branch, labels it
  ``port-needs-work`` when a gate failed; when all are green it takes the label off and
  turns auto-merge on, which a port that opened as a draft does not have yet.

**What ports.** The title's conventional type is in ``ports.types``; a breaking change
only with ``ports.breaking``; never Dependabot's, release-please's or a rollout's, whose
files each line has of its own. The ``port <branch>`` label adds a target whatever the
type; ``no-port`` drops the declared ones.

**No loops.** The cherry-pick records ``(cherry picked from commit <sha>)`` and a squash
merge keeps it; a port's branch name also leads back to the pull request it carries, for
a conflict someone committed without that line. A change is never carried to a branch
that already holds one of those commits: it came from there. A target that already has this pull request's port (open,
merged or closed: someone decided) is left out too.

**A unit the target lacks.** ``ci.port_unit_file`` names the file that marks a top-level
directory as a unit (``__manifest__.py``). When every unit a pull request changes is
missing on the target, there is nothing to cherry-pick onto: an issue asks for the unit
to be migrated instead. A pull request that adds the unit itself ports like any other.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from standards_core.ci import automerge, branches, conventional, notice
from standards_core.common import github
from standards_core.common.report import ConfigError

if TYPE_CHECKING:
    from standards_core.product import Product

MODULE = "ports"
NEEDS_WORK = "port-needs-work"
NEEDS_HUMAN = "port-needs-human"
MIGRATE = "port-migrate"
NO_PORT = "no-port"
LABEL_PREFIX = "port "
# A port's branch ends in a number: one ending in `.0` would match a series ruleset (`*.0`).
BRANCH_PREFIX = "port/"

_BRANCH = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
_PICKED = re.compile(r"\(cherry picked from commit ([0-9a-f]{40})\)")
_PORT_HEAD = re.compile(r"port/[A-Za-z0-9][A-Za-z0-9._-]*/([0-9]+)")
# Lines a change can have come through: more than any fleet has.
_MAX_HOPS = 10


def branch_name(target: str, number: int) -> str:
    return f"{BRANCH_PREFIX}{target}/{number}"


@dataclass
class Plan:
    number: int
    targets: list[str] = field(default_factory=list)
    # target → why it is left out
    skipped: dict[str, str] = field(default_factory=dict)
    # target → the units it lacks (an issue, not a port)
    missing: dict[str, list[str]] = field(default_factory=dict)


def _names(pr: Mapping[str, Any]) -> list[str]:
    return [label.get("name") or "" for label in pr.get("labels") or []]


def explicit(pr: Mapping[str, Any]) -> list[str]:
    """The targets the pull request's ``port <branch>`` labels name."""
    out = []
    for name in _names(pr):
        target = name.removeprefix(LABEL_PREFIX).strip()
        if name.startswith(LABEL_PREFIX) and _BRANCH.fullmatch(target):
            out.append(target)
    return out


def refusal(pr: Mapping[str, Any], cfg: Mapping[str, Any]) -> str:
    """Why the declared targets don't apply to ``pr``, or ``""``."""
    head = (pr.get("head") or {}).get("ref") or ""
    login = (pr.get("user") or {}).get("login") or ""
    if NO_PORT in _names(pr):
        return f"labelled {NO_PORT}"
    if login in branches.DEPENDABOT_LOGINS:
        return "Dependabot's: each line has its own dependencies"
    if head.startswith((branches.BOT_BRANCHES, branches.RELEASE_PREFIX)):
        return f"{head} is a release or rollout: each line has its own"
    commit = conventional.parse(f"{pr.get('title') or ''}\n\n{pr.get('body') or ''}")
    if commit is None:
        return "the title is no conventional commit"
    if commit.type not in cfg["types"]:
        return f"{commit.type} is not in ports.types"
    if commit.breaking and not cfg["breaking"]:
        return "a breaking change, and ports.breaking is off"
    return ""


class Planner:
    """Reads what the plan of one merged pull request needs, each thing once."""

    def __init__(self, product: Product, repo: str, cfg: Mapping[str, Any]) -> None:
        self.product = product
        self.repo = repo
        self.cfg = cfg

    def _contains(self, branch: str, sha: str) -> bool:
        """Whether ``branch`` holds ``sha``; a commit GitHub does not know is not held."""
        data = github.get_or_none(
            f"repos/{self.repo}/compare/{quote(branch, safe='')}...{sha}"
        )
        return data is not None and data.get("ahead_by") == 0

    def _origins(self, pr: Mapping[str, Any]) -> list[str]:
        """The merge of ``pr``, and every commit the change was carried from: those its
        ``(cherry picked from commit …)`` lines name, and the merges its port branches
        lead back to."""
        found = self._picked(pr)
        for _ in range(_MAX_HOPS):
            m = _PORT_HEAD.fullmatch((pr.get("head") or {}).get("ref") or "")
            if m is None:
                break
            pr = pull(self.repo, int(m[1]))
            if not pr.get("merge_commit_sha"):
                break
            found += [s for s in self._picked(pr) if s not in found]
        return found

    def _picked(self, pr: Mapping[str, Any]) -> list[str]:
        sha = pr["merge_commit_sha"]
        merged = github.get(f"repos/{self.repo}/commits/{sha}") or {}
        messages = [(merged.get("commit") or {}).get("message") or ""]
        commits = github.get(
            f"repos/{self.repo}/pulls/{pr['number']}/commits?per_page=100",
            paginate=True,
        )
        messages += [
            (c.get("commit") or {}).get("message") or "" for c in commits or []
        ]
        found = [sha]
        for message in messages:
            found += [s for s in _PICKED.findall(message) if s not in found]
        return found

    def _ported(self, target: str, number: int) -> str:
        """The state of this pull request's port to ``target``, or ``""``."""
        owner = self.repo.split("/")[0]
        head = quote(f"{owner}:{branch_name(target, number)}", safe="")
        found = github.get(f"repos/{self.repo}/pulls?state=all&head={head}") or []
        if not found:
            return ""
        port = found[0]
        state = "merged" if port.get("merged_at") else port.get("state")
        return f"#{port['number']} is its port ({state})"

    def _units(self, pr: Mapping[str, Any]) -> list[str]:
        """The units ``pr`` changes; ``[]`` when it changes anything outside a unit, or
        adds one: those port whatever the target has."""
        marker = self.product.ci.port_unit_file
        if not marker:
            return []
        files = github.get(
            f"repos/{self.repo}/pulls/{pr['number']}/files?per_page=100", paginate=True
        )
        tops: set[str] = set()
        for item in files or []:
            top, sep, rest = (item.get("filename") or "").partition("/")
            if not sep:
                return []
            if rest == marker and item.get("status") == "added":
                return []
            tops.add(top)
        base = pr["merge_commit_sha"]
        for top in tops:
            if not self._exists(f"{top}/{marker}", base):
                return []
        return sorted(tops)

    def _exists(self, path: str, ref: str) -> bool:
        endpoint = f"repos/{self.repo}/contents/{quote(path)}?ref={quote(ref, safe='')}"
        return github.get_or_none(endpoint) is not None

    def plan(self, pr: Mapping[str, Any], *, again: bool = False) -> Plan:
        """The ports of ``pr`` (GitHub's pull request document). With ``again``, a port
        that was closed or merged before does not stop a new one."""
        number = pr["number"]
        out = Plan(number)
        if not pr.get("merged_at"):
            raise ConfigError(f"#{number} is not merged: only a merged change ports")
        base = pr["base"]["ref"]
        named = explicit(pr)
        reason = refusal(pr, self.cfg)
        wanted = list(named)
        for target in self.cfg["to"]:
            if target in wanted:
                continue
            if reason:
                out.skipped[target] = reason
            else:
                wanted.append(target)
        origins: list[str] | None = None
        units: list[str] | None = None
        for target in wanted:
            if target == base:
                out.skipped[target] = "it merged there"
                continue
            if (
                github.get_or_none(
                    f"repos/{self.repo}/branches/{quote(target, safe='')}"
                )
                is None
            ):
                out.skipped[target] = f"there is no branch {target}"
                continue
            if origins is None:
                origins = self._origins(pr)
            held = next((s for s in origins if self._contains(target, s)), "")
            if held:
                out.skipped[target] = f"it already holds {held[:12]}"
                continue
            done = self._ported(target, number)
            if done and not (again and "(open)" not in done):
                out.skipped[target] = done
                continue
            if units is None:
                units = self._units(pr)
            marker = self.product.ci.port_unit_file
            lacks = [u for u in units if not self._exists(f"{u}/{marker}", target)]
            if units and lacks == units:
                out.missing[target] = lacks
                continue
            out.targets.append(target)
        return out


def pull(repo: str, number: int) -> dict:
    return github.get(f"repos/{repo}/pulls/{number}")


def file_issues(product: Product, repo: str, plan: Plan) -> list[str]:
    """One issue per unit a target lacks, unless an open one asks for it already.
    A repository without issues, or a token that may not write them, is a notice."""
    done = []
    if not plan.missing:
        return done
    try:
        have = github.get(
            f"repos/{repo}/issues?state=open&labels={MIGRATE}&per_page=100",
            paginate=True,
        )
        titles = {i.get("title") for i in have or []}
        automerge.ensure_label(product, MIGRATE, repo)
        for target, units in plan.missing.items():
            for unit in units:
                title = f"Migrate {unit} to {target}"
                if title in titles:
                    continue
                body = (
                    f"#{plan.number} changes `{unit}`, which `{target}` does not have,"
                    " so it was not ported. Migrate the whole unit from the line it"
                    f" merged to, or label the pull request `{NO_PORT}` and close this"
                    " if the version does not need it."
                )
                github.request(
                    "POST",
                    f"repos/{repo}/issues",
                    {"title": title, "body": body, "labels": [MIGRATE]},
                )
                done.append(title)
    except github.GitHubError as e:
        notice(f"could not file the migration issue: {e}")
    return done


def _mark(product: Product, pr: Mapping[str, Any]) -> bool:
    """``port-needs-work`` on ``pr``, unless a person has it already."""
    if NEEDS_HUMAN in _names(pr) or NEEDS_WORK in _names(pr):
        return False
    automerge.label(product, pr["html_url"], NEEDS_WORK, _repo(pr))
    return True


def _repo(pr: Mapping[str, Any]) -> str:
    return pr["base"]["repo"]["full_name"]


def finish(
    product: Product,
    repo: str,
    numbers: Sequence[int],
    *,
    auto_merge: bool,
    gates: Sequence[str],
    merge_method: str,
) -> dict[int, str]:
    """What was done with each port just opened: ``needs-work`` for a conflicted draft,
    ``automerge.enable``'s answer for a clean one, ``open`` with auto-merge off."""
    out = {}
    for number in numbers:
        pr = pull(repo, number)
        if pr.get("draft"):
            _mark(product, pr)
            out[number] = "needs-work"
        elif auto_merge:
            out[number] = automerge.enable(
                product,
                pr["html_url"],
                repo,
                pr["base"]["ref"],
                gates,
                merge_method,
                head_sha=pr["head"]["sha"],
            )
        else:
            out[number] = "open"
        print(f"#{number} → {pr['base']['ref']}: {out[number]}")
    return out


def status(
    product: Product,
    repo: str,
    head: str,
    *,
    auto_merge: bool,
    gates: Sequence[str],
    merge_method: str,
) -> str:
    """The open port on branch ``head`` after a CI run: labelled when a gate failed on
    its head commit; the label taken off, and auto-merge turned on, when every gate is
    green there. One held for a person (``needs-review``, ``port-needs-human``) is
    never merged.

    A fix is a push, and whoever pushes it takes the label off first (the ``port``
    skill), so a second failure labels it again: that event is what wakes an agent."""
    if not _PORT_HEAD.fullmatch(head):
        raise ConfigError(f"{head!r} is no port branch (port/<target>/<number>)")
    owner = repo.split("/")[0]
    query = quote(f"{owner}:{head}", safe="")
    found = github.get(f"repos/{repo}/pulls?state=open&head={query}") or []
    if not found:
        return "closed"
    pr = found[0]
    if pr.get("draft"):
        # The conflict is still in it, whatever its checks say.
        return "draft"
    contexts = github.gate_contexts(product, gates)
    state = github.check_state(repo, pr["head"]["sha"], contexts)
    if state == "failed":
        _mark(product, pr)
    elif state == "green":
        if NEEDS_WORK in _names(pr):
            res = github.cli("pr", "edit", pr["html_url"], "--remove-label", NEEDS_WORK)
            if res.code != 0:
                notice(f"could not unlabel {pr['html_url']}: {res.stderr.strip()}")
        if auto_merge and not {"needs-review", NEEDS_HUMAN} & set(_names(pr)):
            automerge.enable(
                product,
                pr["html_url"],
                repo,
                pr["base"]["ref"],
                gates,
                merge_method,
                head_sha=pr["head"]["sha"],
            )
    return state
