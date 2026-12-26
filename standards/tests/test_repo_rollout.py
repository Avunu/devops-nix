"""``<cli> repo rollout``: arguments, the dry-run plan, the product's rollout steps and a
full run with the commands faked (DESIGN §7.2)."""

import base64
import dataclasses
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from kit_nix_tools.product import BUNDLE_PYPROJECT
from support import KIT, STUB, run_cli
from support.repos import K, R, RepoCase, kit_bundle, write_unit

from standards_core.ci import automerge
from standards_core.commands.repo import rollout, targets
from standards_core.common import github
from standards_core.common.github import Result
from standards_core.common.report import EnvError
from standards_core.testing.fakes import flake_lock, git

REV = "a" * 40
FLAKE = '{\n  inputs = {\n    stub-nix.url = "github:example/stub-nix";\n  };\n}\n'


class RolloutCase(RepoCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = write_unit(self.tmp / "unit")
        self.clones[(R, None)] = self.root
        p = mock.patch.object(targets, "clone_branch", return_value="develop")
        p.start()
        self.addCleanup(p.stop)


class TestDryRun(RolloutCase):
    def setUp(self) -> None:
        super().setUp()
        p = mock.patch.object(
            rollout, "sh", side_effect=AssertionError("dry-run ran a command")
        )
        p.start()
        self.addCleanup(p.stop)

    def test_needs_a_target_release(self):
        code, _, err = run_cli(STUB, "repo", "rollout", "--repo", R)
        self.assertEqual(code, 2)
        self.assertIn("--to", err)

    def test_to_must_be_a_release_tag(self):
        code, _, _ = run_cli(STUB, "repo", "rollout", "--repo", R, "--to", "main")
        self.assertEqual(code, 2)

    def test_all_needs_fleet(self):
        code, _, _ = run_cli(STUB, "repo", "rollout", "--all", "--to", "v1.2.0")
        self.assertEqual(code, 2)

    def test_dry_run_prints_the_plan(self):
        code, out, err = run_cli(
            STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0", "--dry-run"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines(),
            [
                f"{R} (develop):",
                "  nix flake update stub-nix",
                "  nix run --no-pure-eval .#stub-init -- --sync",
                "  commit 'chore(deps): stub-nix v1.2.0' on standards/stub-nix",
                "  git push --force-with-lease (not over another author's commits)",
                "  gh pr create --base develop (or edit the open one)",
                "  close the open standards/stub-nix-v* pull requests",
                (
                    "  auto-merge (squash) when develop requires every gate, else"
                    " label needs-review"
                ),
            ],
        )
        self.assertEqual(self.gh.calls, [])
        code, out, _ = run_cli(
            STUB,
            "repo",
            "rollout",
            "--repo",
            R,
            "--to",
            "v1.2.0",
            "--dry-run",
            "--no-auto-merge",
        )
        self.assertNotIn("auto-merge", out)

    def test_dry_run_names_what_the_product_prepares(self):
        seen: list[bool] = []

        def prepare(root, rc, write):
            seen.append(write)
            return ["point flake.nix's stub-nix at its release branch"]

        product = dataclasses.replace(
            STUB, sync=dataclasses.replace(STUB.sync, rollout_prepare=prepare)
        )
        code, out, err = run_cli(
            product, "repo", "rollout", "--repo", R, "--to", "v1.2.0", "--dry-run"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.splitlines()[1], "  point flake.nix's stub-nix at its release branch"
        )
        self.assertEqual(seen, [False])

    def test_the_product_s_rollout_steps_follow_the_update(self):
        product = dataclasses.replace(
            STUB,
            sync=dataclasses.replace(
                STUB.sync, rollout_steps=(("nix", "run", "--no-pure-eval", ".#relock"),)
            ),
        )
        code, out, err = run_cli(
            product, "repo", "rollout", "--repo", R, "--to", "v1.2.0", "--dry-run"
        )
        self.assertEqual(code, 0, err)
        lines = out.splitlines()
        self.assertEqual(
            lines[1:4],
            [
                "  nix flake update stub-nix",
                "  nix run --no-pure-eval .#relock",
                "  nix run --no-pure-eval .#stub-init -- --sync",
            ],
        )

    def test_profile_to_skips_a_builtin_profile(self):
        code, out, err = run_cli(
            STUB, "repo", "rollout", "--repo", R, "--profile-to", "latest", "--dry-run"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.strip(), f"{R}: skipped, its profile is the built-in 'recommended'"
        )

    def test_a_repository_without_the_table_is_skipped(self):
        self.clones[(R, None)] = write_unit(self.tmp / "bare", opted_in=False)
        code, out, err = run_cli(
            STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0", "--dry-run"
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), f"{R}: skipped, no [tool.stub-nix]")


class TestSetProfileRef(RolloutCase):
    def test_only_the_table_s_profile_line_changes(self):
        path = self.tmp / "pyproject.toml"
        text = (
            '[tool.other]\nprofile = "keep"\n\n'
            '[tool.stub-nix]\nschema = 1\nprofile = "github:example/p/v1"\n'
        )
        path.write_text(text)
        self.assertTrue(rollout.set_profile_ref(STUB, path, "github:example/p/v2"))
        self.assertEqual(path.read_text(), text.replace("p/v1", "p/v2"))
        self.assertFalse(rollout.set_profile_ref(STUB, path, "latest"))
        self.assertFalse(rollout.set_profile_ref(STUB, path, "github:example/p/v2"))


BOT = "example-release[bot]"
WORKFLOW = ".github/workflows/rollout.yml"
#: The engine's rollout workflow at the release, as the contents API returns it.
ROLLOUT_YML = f"repos/example/stub-nix/contents/{WORKFLOW}?ref=v1.2.0"
TAG_SHA = "c" * 40
NEWER = "d" * 40
OLD = REV
IDENTITY = {
    "GIT_AUTHOR_NAME": "Rollout Person",
    "GIT_AUTHOR_EMAIL": "person@example.com",
    "GIT_COMMITTER_NAME": "Rollout Person",
    "GIT_COMMITTER_EMAIL": "person@example.com",
}
SUBJECT = "chore(deps): stub-nix v1.2.0"
HEAD = "standards/stub-nix"
OPEN = f"repos/{R}/pulls?state=open&head=example:{HEAD}"
PR5 = "https://github.com/example/demo_unit/pull/5"
PR9 = "https://github.com/example/demo_unit/pull/9"
#: The stub with its rollout workflow named, so the bot is read from the engine.
ROLLOUT_STUB = dataclasses.replace(
    STUB, engine=dataclasses.replace(STUB.engine, rollout_workflow=WORKFLOW)
)


def contents(text: str) -> dict:
    return {"content": base64.b64encode(text.encode()).decode(), "encoding": "base64"}


def push_commit(
    case, name: str, email: str, subject: str, committer: tuple[str, str] | None = None
) -> str:
    """A commit by ``name`` <``email``> (committed by ``committer``, else by the
    author) pushed to standards/stub-nix on ``case``'s origin; its SHA."""
    other = case.tmp / f"other-{len(list(case.tmp.glob('other-*')))}"
    subprocess.run(["git", "clone", "-q", str(case.origin), str(other)], check=True)
    git(other, "checkout", "-q", "-B", HEAD)
    (other / "fix.txt").write_text(f"by {name}\n")
    git(other, "add", "-A")
    who = committer or (name, email)
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": name,
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": who[0],
        "GIT_COMMITTER_EMAIL": who[1],
    }
    subprocess.run(
        ["git", "-C", str(other), "commit", "-q", "-m", subject], check=True, env=env
    )
    git(other, "push", "-q", "-f", "origin", HEAD)
    return git(case.origin, "rev-parse", HEAD).strip()


class OriginCase(RepoCase):
    """A unit on ``develop`` in a local bare ``origin``, a clone of it that
    ``targets.clone`` returns, and ``nix`` faked: the flake update moves stub-nix to
    ``self.locks_to``, sync rewrites ``CONTRIBUTING.md``. ``automerge.disarm`` records
    its calls."""

    product = ROLLOUT_STUB

    def setUp(self) -> None:
        super().setUp()
        env = mock.patch.dict(os.environ, IDENTITY)
        env.start()
        self.addCleanup(env.stop)
        src = write_unit(self.tmp / "src")
        (src / "flake.lock").write_text(json.dumps(flake_lock(FLAKE, rev=OLD)))
        git(src, "add", "-A")
        git(src, "commit", "-q", "-m", "base")
        self.origin = self.tmp / "origin.git"
        subprocess.run(
            ["git", "clone", "-q", "--bare", str(src), str(self.origin)], check=True
        )
        self.clone = self.tmp / "clone"
        subprocess.run(
            ["git", "clone", "-q", str(self.origin), str(self.clone)], check=True
        )
        self.clones[(R, None)] = self.clone
        self.locks_to = TAG_SHA
        self.nix: list[bool | None] = []
        self.disarmed: list[str] = []
        real = rollout.sh

        def fake_sh(cmd, cwd, *, scrub=None):
            if cmd[0] != "nix":
                return real(cmd, cwd, scrub=scrub)
            self.nix.append(scrub)
            if cmd[1:3] == ["flake", "update"]:
                lock = flake_lock(FLAKE, rev=self.locks_to)
                (cwd / "flake.lock").write_text(json.dumps(lock))
            else:
                (cwd / "CONTRIBUTING.md").write_text("rendered\n")
            return ""

        for target, name, kwargs in (
            (rollout, "sh", {"side_effect": fake_sh}),
            (automerge, "disarm", {"side_effect": self.disarm}),
        ):
            p = mock.patch.object(target, name, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        self.gh.routes[("GET", "repos/example/stub-nix/commits/v1.2.0")] = {
            "sha": TAG_SHA
        }
        self.gh.routes[("GET", ROLLOUT_YML)] = contents(
            f"name: rollout\nenv:\n  BOT: {BOT}\n"
        )

    def disarm(self, url: str) -> None:
        self.disarmed.append(url)
        self.gh.cli("pr", "merge", "--disable-auto", url)


class TestForeignCommits(OriginCase):
    """Which commits on standards/stub-nix are the rollout's own: its subject, made by
    exactly the rollout workflow's bot or by you (``own_email``). Nothing else."""

    def foreign(self, bot: str = BOT) -> list[str]:
        return rollout.foreign_commits(
            ROLLOUT_STUB, self.clone, HEAD, "develop", "person@example.com", bot
        )

    def test_the_rollout_bot_is_its_own(self):
        push_commit(self, BOT, f"1+{BOT}@users.noreply.github.com", SUBJECT)
        self.assertEqual(self.foreign(), [])

    def test_your_own_commit_is_its_own(self):
        push_commit(self, "Rollout Person", "person@example.com", SUBJECT)
        self.assertEqual(self.foreign(), [])
        self.assertEqual(self.foreign(bot=""), [])

    def test_another_bot_with_the_subject_is_foreign(self):
        for bot in ("dependabot[bot]", "github-actions[bot]", "other-ci[bot]"):
            with self.subTest(bot=bot):
                push_commit(self, bot, f"1+{bot}@users.noreply.github.com", SUBJECT)
                self.assertEqual(self.foreign(), [bot])

    def test_the_rollout_bot_with_another_subject_is_foreign(self):
        push_commit(self, BOT, f"1+{BOT}@users.noreply.github.com", "fix: other")
        self.assertEqual(self.foreign(), [BOT])

    def test_no_bot_known_counts_only_you(self):
        push_commit(self, BOT, f"1+{BOT}@users.noreply.github.com", SUBJECT)
        self.assertEqual(self.foreign(bot=""), [BOT])

    def test_the_rollout_bots_commit_amended_by_someone_else_is_foreign(self):
        push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            SUBJECT,
            committer=("Maintainer", "m@example.com"),
        )
        self.assertEqual(self.foreign(), [BOT, "Maintainer"])


CI_BOT = "example-ci[bot]"
MERGE = f"Merge branch 'develop' into {HEAD}"


class Branches:
    """A working clone of ``case``'s origin for building standards/stub-nix's history:
    commits on develop and on the branch, and merges into the branch, each as a named
    author and pushed at once."""

    def __init__(self, case) -> None:
        self.root = case.tmp / f"work-{len(list(case.tmp.glob('work-*')))}"
        subprocess.run(
            ["git", "clone", "-q", str(case.origin), str(self.root)], check=True
        )

    def run(self, *args: str, who: str = "Human", check: bool = True) -> int:
        env = {
            **os.environ,
            "GIT_AUTHOR_NAME": who,
            "GIT_AUTHOR_EMAIL": f"{who}@example.com",
            "GIT_COMMITTER_NAME": who,
            "GIT_COMMITTER_EMAIL": f"{who}@example.com",
        }
        cmd = ["git", "-c", "maintenance.auto=false", "-C", str(self.root), *args]
        res = subprocess.run(cmd, check=False, env=env, capture_output=True, text=True)
        if check and res.returncode != 0:
            raise AssertionError(f"{args}: {res.stderr}")
        return res.returncode

    def commit(self, branch: str, path: str, text: str, who: str, subject: str) -> None:
        """A commit on ``branch`` (made from develop when origin has none) that writes
        ``path``, pushed."""
        self.run("fetch", "-q", "origin")
        has = self.run("rev-parse", "-q", "--verify", f"origin/{branch}", check=False)
        self.run(
            "checkout",
            "-q",
            "-B",
            branch,
            f"origin/{branch}" if has == 0 else "origin/develop",
        )
        (self.root / path).write_text(text)
        self.run("add", "-A")
        self.run("commit", "-q", "-m", subject, who=who)
        self.run("push", "-q", "origin", f"HEAD:refs/heads/{branch}")

    def merge(
        self,
        source: str = "develop",
        who: str = CI_BOT,
        edit: tuple[str, str] | None = None,
        resolve: str | None = None,
    ) -> None:
        """Merge ``origin/<source>`` into standards/stub-nix as ``who``, pushed: with
        ``edit`` (path, text) written into the merge, with ``resolve`` the text every
        conflicted file is resolved to."""
        self.run("fetch", "-q", "origin")
        self.run("checkout", "-q", "-B", HEAD, f"origin/{HEAD}")
        subject = f"Merge branch '{source}' into {HEAD}"
        code = self.run(
            "merge", "-q", "--no-ff", "--no-commit", f"origin/{source}", check=False
        )
        if code != 0:
            assert resolve is not None, "the merge conflicts"
            files = subprocess.run(
                ["git", "-C", str(self.root), "diff", "--name-only", "--diff-filter=U"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.split()
            for f in files:
                (self.root / f).write_text(resolve)
        if edit:
            (self.root / edit[0]).write_text(edit[1])
        self.run("add", "-A")
        self.run("commit", "-q", "-m", subject, who=who)
        self.run("push", "-q", "origin", f"HEAD:refs/heads/{HEAD}")


class TestIntegrationMerges(OriginCase):
    """A clean merge of develop into standards/stub-nix (an app's update-branches job)
    is no one's commit; any other merge is its author's."""

    def setUp(self) -> None:
        super().setUp()
        self.work = Branches(self)
        push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            "chore(deps): stub-nix v1.1.0",
        )

    def foreign(self) -> list[str]:
        # The rollout's clone is fresh: it has develop as origin has it now.
        git(self.clone, "fetch", "-q", "origin")
        return rollout.foreign_commits(
            ROLLOUT_STUB, self.clone, HEAD, "develop", "person@example.com", BOT
        )

    def advance_develop(self, n: int) -> None:
        self.work.commit("develop", f"dev{n}.txt", f"{n}\n", "Dev", f"feat: {n}")

    def test_clean_merges_of_develop_are_no_one_s(self):
        for n in range(3):
            self.advance_develop(n)
            self.work.merge()
        self.assertEqual(self.foreign(), [])

    def test_the_rollout_workflow_asks_the_same(self):
        """``ci rollout-authors``: one name per line, nothing for a clean merge."""

        def authors() -> list[str]:
            args = ("--head", HEAD, "--integration", "develop", "--bot", BOT)
            code, out, err = run_cli(
                ROLLOUT_STUB,
                "ci",
                "rollout-authors",
                "--worktree",
                str(self.clone),
                *args,
            )
            self.assertEqual(code, 0, err)
            return out.splitlines()

        self.advance_develop(1)
        self.work.merge()
        self.assertEqual(authors(), [])
        self.work.commit(HEAD, "hand.txt", "hand\n", "Human", "fix: by hand")
        self.assertEqual(authors(), ["Human"])

    def test_a_merge_with_a_conflict_resolved_is_foreign(self):
        self.work.commit("develop", "fix.txt", "develop's\n", "Dev", "fix: develop")
        self.work.merge(resolve="resolved\n")
        self.assertEqual(self.foreign(), [CI_BOT])

    def test_a_merge_with_an_edit_of_its_own_is_foreign(self):
        self.advance_develop(1)
        self.work.merge(edit=("extra.txt", "slipped in\n"))
        self.assertEqual(self.foreign(), [CI_BOT])

    def test_a_merge_of_another_branch_is_foreign(self):
        self.work.commit("feature", "feature.txt", "f\n", "Feature", "feat: f")
        self.work.merge("feature")
        self.assertCountEqual(self.foreign(), [CI_BOT, "Feature"])

    def test_a_hand_commit_among_clean_merges_is_the_only_foreign_one(self):
        self.advance_develop(1)
        self.work.merge()
        self.work.commit(HEAD, "hand.txt", "hand\n", "Human", "fix: by hand")
        self.advance_develop(2)
        self.work.merge()
        self.assertEqual(self.foreign(), ["Human"])

    def test_without_merge_tree_write_tree_a_merge_is_foreign(self):
        """A git before 2.38 has no ``merge-tree --write-tree``: the merge stays
        foreign."""
        self.advance_develop(1)
        self.work.merge()
        sh = rollout.sh

        def old_git(cmd, cwd, *, scrub=None):
            if "merge-tree" in cmd:
                raise EnvError("git merge-tree: unknown option `write-tree'")
            return sh(cmd, cwd, scrub=scrub)

        with mock.patch.object(rollout, "sh", side_effect=old_git):
            self.assertEqual(self.foreign(), [CI_BOT])

    def test_the_rollout_replaces_a_branch_kept_current_by_merges(self):
        for n in range(2):
            self.advance_develop(n)
            self.work.merge()
        seen = git(self.origin, "rev-parse", HEAD).strip()
        fresh = self.tmp / "fresh"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(fresh)], check=True)
        self.clones[(R, None)] = fresh
        self.gh.routes[("GET", OPEN)] = [{"number": 5, "html_url": PR5}]
        self.gh.routes[("GET", f"repos/{R}/pulls?state=open&per_page=100")] = []
        code, out, err = run_cli(
            ROLLOUT_STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0"
        )
        self.assertEqual(code, 0, out + err)
        self.assertNotIn("has commits by", out + err)
        pushed = git(self.origin, "rev-parse", HEAD).strip()
        self.assertNotEqual(pushed, seen)
        self.assertEqual(
            git(self.origin, "log", "-1", "--format=%s", HEAD).strip(), SUBJECT
        )
        # One commit on develop: the merges are gone, and develop's work is kept.
        self.assertEqual(
            git(self.origin, "rev-list", "--count", f"develop..{HEAD}").strip(), "1"
        )
        self.assertEqual(
            git(self.origin, "rev-parse", f"{HEAD}^").strip(),
            git(self.origin, "rev-parse", "develop").strip(),
        )
        self.assertEqual(self.disarmed[:1], [PR5])
        self.assertTrue(any(c[:3] == ("pr", "edit", "5") for c in self.gh.cli_calls))


LOCKED = {"owner": "example", "repo": "stub-nix"}


class TestRolloutBot(RepoCase):
    """The rollout workflow's env.BOT, read from the engine repository the lock names
    at the release (``engine.rollout_workflow``)."""

    def test_reads_env_bot(self):
        self.gh.routes[("GET", ROLLOUT_YML)] = contents(
            f"on: push\nenv:\n  BOT: {BOT}\n"
        )
        self.assertEqual(rollout.rollout_bot(ROLLOUT_STUB, LOCKED, "v1.2.0"), BOT)

    def test_no_workflow_named_is_none(self):
        self.gh.routes[("GET", ROLLOUT_YML)] = contents(f"env:\n  BOT: {BOT}\n")
        self.assertEqual(rollout.rollout_bot(STUB, LOCKED, "v1.2.0"), "")
        self.assertEqual(self.gh.calls, [])

    def test_unreadable_or_odd_is_none(self):
        cases = {
            "missing": None,
            "server error": 502,
            "not yaml": contents("env: [\n"),
            "no env": contents("on: push\n"),
            "not a bot login": contents("env:\n  BOT: someone\n"),
            "not base64": {"content": "!!"},
        }
        for name, answer in cases.items():
            with self.subTest(name):
                self.gh.routes.pop(("GET", ROLLOUT_YML), None)
                if answer is not None:
                    self.gh.routes[("GET", ROLLOUT_YML)] = answer
                self.assertEqual(
                    rollout.rollout_bot(ROLLOUT_STUB, LOCKED, "v1.2.0"), ""
                )


class TestRolloutByHand(OriginCase):
    def setUp(self) -> None:
        super().setUp()
        self.gh.routes[("GET", OPEN)] = []
        self.gh.routes[("GET", f"repos/{R}/pulls?state=open&per_page=100")] = [
            {"number": 3, "head": {"ref": "standards/stub-nix-v1.1.0"}},
            {"number": 4, "head": {"ref": "dependabot/nix/x"}},
        ]
        self.gh.cli_results[("pr", "create")] = Result(0, f"{PR9}\n")

    def test_each_line_gets_a_pull_request_of_its_own(self):
        """develop and next, both integration branches: two branches, two bases."""
        work = self.tmp / "next"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(work)], check=True)
        git(work, "checkout", "-q", "-b", "next")
        write_unit(work, branch="next", integration="next")
        git(work, "push", "-q", "origin", "next")
        self.clones[(R, "develop")] = self.clone
        self.clones[(R, "next")] = work
        # Each rollout clones afresh.
        fresh = iter(range(9))

        def clone(product, repo, branch=None, depth=1):
            if branch:
                return self.clones.get((repo, branch))
            dest = self.tmp / f"fresh{next(fresh)}"
            subprocess.run(
                ["git", "clone", "-q", str(self.origin), str(dest)], check=True
            )
            return dest

        further = "standards/next/stub-nix"
        self.gh.routes[("GET", OPEN.replace(HEAD, further))] = []
        path = self.tmp / "fleet.json"
        entry = {"repo": R, "branches": ["develop", "next"]}
        path.write_text(json.dumps({"schema": 1, "repos": [entry]}))
        with mock.patch.object(targets, "clone", side_effect=clone):
            code, text = self.run_rollout("--fleet", str(path))
        self.assertEqual(code, 0, text)
        creates = [c for c in self.gh.cli_calls if c[:2] == ("pr", "create")]
        self.assertEqual(
            [(c[c.index("--base") + 1], c[c.index("--head") + 1]) for c in creates],
            [("develop", HEAD), ("next", further)],
        )
        for branch, base in ((HEAD, "develop"), (further, "next")):
            parent = git(self.origin, "rev-parse", f"{branch}^").strip()
            self.assertEqual(parent, git(self.origin, "rev-parse", base).strip())
        closes = [c for c in self.gh.cli_calls if c[:2] == ("pr", "close")]
        self.assertEqual(len(closes), 1, "the old pull requests are closed once")

    def run_rollout(self, *extra: str, product=ROLLOUT_STUB) -> tuple[int, str]:
        code, out, err = run_cli(
            product, "repo", "rollout", "--repo", R, "--to", "v1.2.0", *extra
        )
        return code, out + err

    def pushed(self) -> str:
        return git(self.origin, "rev-parse", HEAD).strip()

    def subject(self) -> str:
        return git(self.origin, "log", "-1", "--format=%s", HEAD).strip()

    def test_pushes_the_one_branch_and_opens_the_pr(self):
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn(f"{R}: {PR9}", text)
        self.assertEqual(self.subject(), SUBJECT)
        self.assertEqual(self.nix, [True, True], "nix runs scrubbed")
        clis = [c[:3] for c in self.gh.cli_calls]
        self.assertIn(("pr", "create", "-R"), clis)
        create = next(c for c in self.gh.cli_calls if c[:2] == ("pr", "create"))
        self.assertIn(
            "Rolled out with `stub-nix repo rollout`.\n\nstub-nix v1.2.0", create
        )
        self.assertIn(("pr", "close", "3"), clis)
        self.assertNotIn(("pr", "close", "4"), clis)
        # The gates do not protect the branch here: needs-review, never merge --auto.
        self.assertFalse(
            any(c[:3] == ("pr", "merge", "--auto") for c in self.gh.cli_calls)
        )
        self.assertTrue(any("needs-review" in c for c in self.gh.cli_calls))

    def test_the_product_prepares_the_clone_first(self):
        seen: list[bool] = []

        def prepare(root, rc, write):
            seen.append(write)
            if write:
                (root / "prepared.txt").write_text("prepared\n")
            return ["point the flake at the release branch"]

        product = dataclasses.replace(
            ROLLOUT_STUB,
            sync=dataclasses.replace(ROLLOUT_STUB.sync, rollout_prepare=prepare),
        )
        code, text = self.run_rollout(product=product)
        self.assertEqual(code, 0, text)
        self.assertEqual(seen, [True])
        self.assertEqual(git(self.origin, "show", f"{HEAD}:prepared.txt"), "prepared\n")

    def test_auto_merge_names_the_commit_it_pushed(self):
        with mock.patch.object(github, "gates_protected", return_value=True):
            code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn(
            (
                "pr",
                "merge",
                "--auto",
                "--squash",
                "--match-head-commit",
                self.pushed(),
                PR9,
            ),
            self.gh.cli_calls,
        )

    def test_turns_off_an_earlier_auto_merge_before_the_push(self):
        """GitHub keeps auto-merge on across a push: the open PR's comes off while the
        branch is still at the earlier rollout's commit."""
        before = push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            "chore(deps): stub-nix v1.1.0",
        )
        self.gh.routes[("GET", OPEN)] = [{"number": 5, "html_url": PR5}]
        seen = []
        cli = self.gh.cli

        def record(*args):
            if args[:3] == ("pr", "merge", "--disable-auto"):
                seen.append(self.pushed())
            return cli(*args)

        with mock.patch.object(self.gh, "cli", side_effect=record):
            code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertEqual(self.disarmed[:1], [PR5])
        self.assertTrue(seen and seen[0] == before, (seen, before))
        self.assertNotEqual(self.pushed(), before)
        # The open pull request is edited, not opened again.
        self.assertTrue(any(c[:3] == ("pr", "edit", "5") for c in self.gh.cli_calls))
        self.assertFalse(any(c[:2] == ("pr", "create") for c in self.gh.cli_calls))

    def test_a_failed_disarm_pushes_nothing(self):
        before = push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            "chore(deps): stub-nix v1.1.0",
        )
        self.gh.routes[("GET", OPEN)] = [{"number": 5, "html_url": PR5}]
        with mock.patch.object(automerge, "disarm", side_effect=EnvError("still on")):
            code, text = self.run_rollout()
        self.assertEqual(code, 1, text)
        self.assertIn("still on", text)
        self.assertEqual(self.pushed(), before)

    def test_runs_again_over_its_own_commit(self):
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        again = self.tmp / "clone2"
        subprocess.run(["git", "clone", "-q", str(self.origin), str(again)], check=True)
        self.clones[(R, None)] = again
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertNotIn("skipped", text)
        self.assertEqual(sum(c[:2] == ("pr", "create") for c in self.gh.cli_calls), 2)

    def test_updates_over_the_rollout_bots_commit(self):
        push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            "chore(deps): stub-nix v1.1.0",
        )
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertNotIn("has commits by", text)
        self.assertEqual(self.subject(), SUBJECT)

    def test_without_the_workflow_the_bot_s_commit_pauses(self):
        """A product that names no rollout workflow counts only your own commits."""
        push_commit(
            self,
            BOT,
            f"1+{BOT}@users.noreply.github.com",
            "chore(deps): stub-nix v1.1.0",
        )
        code, text = self.run_rollout(product=STUB)
        self.assertEqual(code, 0, text)
        self.assertIn(f"has commits by {BOT}", text)

    def test_pauses_on_another_bots_rollout_subject(self):
        bot = "dependabot[bot]"
        before = push_commit(
            self, bot, "1+dependabot[bot]@users.noreply.github.com", SUBJECT
        )
        self.gh.routes[("GET", OPEN)] = [{"number": 5, "html_url": PR5}]
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn(f"has commits by {bot}", text)
        self.assertEqual(self.pushed(), before)

    def latest_pr(self, state: str, head_sha: str) -> None:
        query = f"state=all&head=example:{HEAD}&sort=created&direction=desc&per_page=1"
        self.gh.routes[("GET", f"repos/{R}/pulls?{query}")] = [
            {"number": 5, "state": state, "head": {"sha": head_sha}}
        ]

    def test_replaces_the_branch_a_closed_pr_left(self):
        """Closing (or squash-merging) the PR lifts the pause: no open PR holds the
        commits."""
        before = push_commit(self, "Human", "h@example.com", "fix")
        self.latest_pr("closed", before)
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn("replacing it", text)
        self.assertEqual(self.subject(), SUBJECT)

    def test_keeps_a_branch_that_moved_after_its_pr_closed(self):
        before = push_commit(self, "Human", "h@example.com", "fix")
        self.latest_pr("closed", "f" * 40)
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn("has commits by Human", text)
        self.assertEqual(self.pushed(), before)

    def test_leaves_a_branch_with_someone_elses_commit(self):
        before = push_commit(self, "Human", "h@example.com", "fix")
        self.gh.routes[("GET", OPEN)] = [{"number": 5, "html_url": PR5}]
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertIn(f"{R}: skipped, {HEAD} has commits by Human", text)
        self.assertEqual(self.pushed(), before)
        comment = next(c for c in self.gh.cli_calls if c[:3] == ("pr", "comment", "5"))
        self.assertIn("`stub-nix repo rollout` did not update", comment[-1])
        self.assertFalse(any(c[:2] == ("pr", "create") for c in self.gh.cli_calls))
        self.assertEqual(self.disarmed, [])

    def test_no_auto_merge_turns_off_an_earlier_one(self):
        code, text = self.run_rollout("--no-auto-merge")
        self.assertEqual(code, 0, text)
        self.assertEqual(self.disarmed, [PR9])
        self.assertFalse(
            any(c[:3] == ("pr", "merge", "--auto") for c in self.gh.cli_calls)
        )

    def test_a_lock_short_of_the_release_fails(self):
        self.locks_to = NEWER
        code, text = self.run_rollout()
        self.assertEqual(code, 1)
        self.assertIn("its release branch has not reached that release", text)
        self.assertEqual(git(self.origin, "branch", "--list").split(), ["*", "develop"])

    def test_nothing_changed_is_already_current(self):
        self.locks_to = OLD
        self.gh.routes[("GET", "repos/example/stub-nix/commits/v1.2.0")] = {"sha": OLD}
        (self.clone / "CONTRIBUTING.md").write_text("rendered\n")
        git(self.clone, "add", "-A")
        git(self.clone, "commit", "-q", "-m", "rendered")
        git(self.clone, "push", "-q", "origin", "HEAD:develop")
        code, text = self.run_rollout()
        self.assertEqual(code, 0, text)
        self.assertEqual(text.strip(), f"{R}: already current")
        self.assertEqual(self.gh.cli_calls, [])


class TestProfileToInKit(RepoCase):
    """§15.CR1: ``--profile-to`` rewrites the clone's config file, kit/pyproject.toml,
    and creates no root pyproject.toml."""

    product = KIT

    def setUp(self) -> None:
        super().setUp()
        self.root = kit_bundle(self.tmp / "bundle", in_kit=True)
        self.clones[(K, None)] = self.root
        self.commands: list[list[str]] = []
        for target, name, kwargs in (
            (targets, "clone_branch", {"return_value": "develop"}),
            (rollout, "_org_profile", {"return_value": True}),
            (rollout, "sh", {"side_effect": self.sh}),
        ):
            p = mock.patch.object(target, name, **kwargs)
            p.start()
            self.addCleanup(p.stop)
        self.gh.cli_results[("pr", "create")] = Result(
            0, "https://github.com/example/kit-bundle/pull/2\n"
        )
        open_prs = f"repos/{K}/pulls?state=open&head=example:standards/profile-"
        self.gh.routes[("GET", open_prs)] = []

    def sh(self, cmd: list[str], cwd: Path, **_kwargs) -> str:
        self.commands.append(cmd)
        if cmd[:3] == ["nix", "flake", "update"]:
            (cwd / "flake.lock").write_text(
                '{"version": 7, "root": "root", "nodes": {"root": {}}}'
            )
        if cmd[0] == "git" and "status" in cmd:
            return git(cwd, "status", "--porcelain")
        return ""

    def test_the_profile_line_in_kit_changes(self):
        code, out, err = run_cli(
            KIT,
            "repo",
            "rollout",
            "--repo",
            K,
            "--profile-to",
            "github:example/p/release",
        )
        self.assertEqual(code, 0, err)
        self.assertIn("https://github.com/example/kit-bundle/pull/2", out)
        text = (self.root / "kit/pyproject.toml").read_text()
        self.assertTrue(text.startswith(BUNDLE_PYPROJECT), text)
        self.assertIn('profile = "github:example/p/release"\n', text)
        self.assertFalse((self.root / "pyproject.toml").exists())
        self.assertIn(["nix", "flake", "update", "standards-profile"], self.commands)


TS = "c" * 40


class EmitCase(RolloutCase):
    """``--emit-patch``: the plan job. ``nix`` is faked (the update writes the lock at
    ``self.lock_rev``, the sync step edits a file); git runs for real, with ``fetch``
    standing in for the remote by setting ``origin/develop`` to ``develop``."""

    def setUp(self) -> None:
        super().setUp()
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self.lock_rev = TS
        self.calls: list[tuple[list[str], bool | None]] = []
        self.prepared: list[bool] = []
        p = mock.patch.object(rollout, "sh", side_effect=self.sh)
        p.start()
        self.addCleanup(p.stop)
        self.out = self.tmp / "out"

    def sh(self, cmd: list[str], cwd: Path, *, scrub: bool | None = None) -> str:
        self.calls.append((cmd, scrub))
        if cmd[:3] == ["nix", "flake", "update"]:
            lock = flake_lock(FLAKE, rev=self.lock_rev)
            (cwd / "flake.lock").write_text(json.dumps(lock, indent=2) + "\n")
            return ""
        if cmd[:2] == ["nix", "run"]:
            (cwd / "CONTRIBUTING.md").write_text("# rendered by the release\n")
            return ""
        args = cmd[1 + len(rollout._GIT_SAFE) :]
        if args[:1] == ["fetch"]:
            branch = args[-1].rpartition("/")[2]
            git(cwd, "update-ref", f"refs/remotes/origin/{branch}", branch)
            return ""
        try:
            return git(cwd, *args)
        except subprocess.CalledProcessError as e:
            raise EnvError(f"git {' '.join(args)}: {e.stderr}") from e

    def emit(self, *extra: str, product=STUB) -> tuple[int, str, str]:
        return run_cli(
            product,
            "repo",
            "rollout",
            "--repo",
            R,
            "--to",
            "v1.2.0",
            "--base",
            self.base,
            "--emit-patch",
            str(self.out),
            *extra,
        )

    def meta(self) -> dict:
        return json.loads((self.out / "meta.json").read_text())


class TestEmitPatch(EmitCase):
    def test_the_plan_writes_the_patch_and_meta(self):
        code, out, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 0, err)
        self.assertIn(f"{R}: patch (", out)
        self.assertEqual(
            self.meta(),
            {
                "repo": R,
                "integration": "develop",
                "base_sha": self.base,
                "tag": "v1.2.0",
                "tag_sha": TS,
                "state": "patch",
                "tools_version": STUB.identity.version,
            },
        )
        patch = (self.out / "patch").read_bytes()
        self.assertIn(b"+++ b/flake.lock", patch)
        self.assertIn(b"+# rendered by the release", patch)
        # The patch applies to the base: what the publish job does with it.
        git(self.root, "checkout", "-q", "-f", self.base)
        git(self.root, "clean", "-fdq")
        git(self.root, "apply", "--check", str(self.out / "patch"))
        self.assertEqual(self.gh.calls, [], "with --tag-sha the plan reads no GitHub")
        self.assertEqual(self.gh.cli_calls, [])

    def test_the_repository_s_code_runs_scrubbed(self):
        code, _, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 0, err)
        nix = [scrub for cmd, scrub in self.calls if cmd[0] == "nix"]
        self.assertEqual(nix, [True, True])
        for cmd, _scrub in self.calls:
            if cmd[0] == "git":
                self.assertEqual(tuple(cmd[1:5]), rollout._GIT_SAFE, cmd)

    def test_another_commit_after_the_update_is_superseded(self):
        self.lock_rev = "d" * 40
        code, out, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 0, err)
        self.assertIn("superseded", out)
        self.assertEqual(self.meta()["state"], "superseded")
        self.assertFalse((self.out / "patch").exists())

    def test_without_tag_sha_github_says_whether_the_branch_moved_past(self):
        self.lock_rev = "d" * 40
        self.gh.routes[("GET", "repos/example/stub-nix/commits/v1.2.0")] = {"sha": TS}
        compare = f"repos/example/stub-nix/compare/{TS}...{'d' * 40}"
        self.gh.routes[("GET", compare)] = {"status": "ahead"}
        code, _, err = self.emit()
        self.assertEqual(code, 0, err)
        self.assertEqual(self.meta()["state"], "superseded")
        self.assertEqual(self.meta()["tag_sha"], TS)
        self.gh.routes[("GET", compare)] = {"status": "behind"}
        code, _, err = self.emit()
        self.assertEqual(code, 1)
        self.assertIn("has not reached that release", err)

    def test_nothing_to_change_is_noop(self):
        lock = flake_lock(FLAKE, rev=TS)
        (self.root / "flake.lock").write_text(json.dumps(lock, indent=2) + "\n")
        (self.root / "CONTRIBUTING.md").write_text("# rendered by the release\n")
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "current")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        code, out, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.meta()["state"], "noop")
        self.assertEqual((self.out / "patch").read_bytes(), b"")
        self.assertIn("noop (0 bytes)", out)

    def test_a_base_off_the_integration_branch_fails(self):
        git(self.root, "checkout", "-q", "-b", "side")
        git(self.root, "commit", "-q", "--allow-empty", "-m", "side")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        git(self.root, "checkout", "-q", "develop")
        code, _, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 1)
        self.assertIn(f"--base {self.base[:12]} is not on develop", err)

    def test_a_further_version_s_branch(self):
        """``--integration``: a branch that names itself, not the default branch's."""
        git(self.root, "checkout", "-q", "-b", "next")
        config = self.root / "pyproject.toml"
        table = "[tool.stub-nix]\n"
        text = config.read_text()
        self.assertEqual(text.count(table), 1)
        named = f'{table}integration-branch = "next"\n'
        config.write_text(text.replace(table, named))
        git(self.root, "commit", "-q", "-am", "next")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        git(self.root, "checkout", "-q", "develop")
        code, _, err = self.emit("--tag-sha", TS)
        self.assertEqual(code, 1)
        self.assertIn("is not on develop", err)
        code, _, err = self.emit("--tag-sha", TS, "--integration", "next")
        self.assertEqual(code, 0, err)
        meta = self.meta()
        self.assertEqual(
            (meta["integration"], meta["base_sha"], meta["state"]),
            ("next", self.base, "patch"),
        )

    def test_a_branch_that_does_not_name_itself_is_refused(self):
        git(self.root, "branch", "release")
        code, _, err = self.emit("--tag-sha", TS, "--integration", "release")
        self.assertEqual(code, 1)
        self.assertIn("the integration branch is develop, not release", err)

    def test_the_product_prepares_the_clone_first(self):
        def prepare(root, rc, write):
            self.prepared.append(write)
            self.assertEqual(rc.integration, "develop")
            self.assertFalse(any(c[0] == "nix" for c, _s in self.calls))
            return ["did a thing"]

        product = dataclasses.replace(
            STUB, sync=dataclasses.replace(STUB.sync, rollout_prepare=prepare)
        )
        code, _, err = self.emit("--tag-sha", TS, product=product)
        self.assertEqual(code, 0, err)
        self.assertEqual(self.prepared, [True])


class TestEmitPatchArguments(RolloutCase):
    def test_bad_combinations_are_exit_2(self):
        base = ["--base", REV]
        to = ["--repo", R, "--to", "v1.2.0"]
        for argv in (
            [*to, "--emit-patch", "d"],
            [*to, *base],
            ["--repo", R, "--emit-patch", "d", *base],
            [*to, "--emit-patch", "d", "--base", "main"],
            ["--all", "--to", "v1.2.0", "--emit-patch", "d", *base],
            ["--repo", R, *to, "--emit-patch", "d", *base],
            [*to, "--emit-patch", "d", *base, "--dry-run"],
            [*to, "--emit-patch", "d", *base, "--profile-to", "latest"],
            [*to, "--tag-sha", REV],
            [*to, "--emit-patch", "d", *base, "--tag-sha", "x"],
            [*to, "--integration", "next"],
            [*to, "--emit-patch", "d", *base, "--integration", "a b"],
        ):
            with self.subTest(argv=argv):
                code, _, err = run_cli(STUB, "repo", "rollout", *argv)
                self.assertEqual(code, 2, err)


class TestScrubbedEnv(RolloutCase):
    def test_no_token_or_key_reaches_the_repository_s_code(self):
        values = {
            "GH_TOKEN": "t",
            "GITHUB_TOKEN": "t",
            "X_API_KEY": "k",
            "db_password": "p",
            "SSH_AUTH_SOCK": "/s",
            "KEEP_ME": "1",
        }
        with mock.patch.dict(os.environ, values):
            env = rollout.scrubbed_env()
        try:
            for name in values:
                self.assertEqual(name in env, name == "KEEP_ME", name)
            self.assertTrue(Path(env["GH_CONFIG_DIR"]).is_dir())
            self.assertEqual(list(Path(env["GH_CONFIG_DIR"]).iterdir()), [])
        finally:
            rollout._cleanup_env()
        self.assertFalse(Path(env["GH_CONFIG_DIR"]).exists())

    def test_git_safe_runs_no_hook(self):
        self.assertEqual(
            rollout.git_safe("status"),
            [
                "git",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.fsmonitor=false",
                "status",
            ],
        )
