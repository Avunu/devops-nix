"""``<cli> repo rollout``: arguments, the dry-run plan, the product's rollout steps and a
full run with the commands faked (DESIGN §7.2)."""

import dataclasses
import json
import os
import subprocess
from pathlib import Path
from unittest import mock

from kit_nix_tools.product import BUNDLE_PYPROJECT
from support import KIT, STUB, run_cli
from support.repos import K, R, RepoCase, kit_bundle, write_unit

from standards_core.commands.repo import rollout, targets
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
                "  commit 'chore(deps): stub-nix v1.2.0' on standards/stub-nix-v1.2.0",
                "  gh pr create --base develop",
                "  gh pr merge --auto --squash",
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
        self.assertNotIn("gh pr merge", out)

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


class TestRun(RolloutCase):
    """A run with every command faked: ``nix flake update`` writes the lock it would."""

    def setUp(self) -> None:
        super().setUp()
        self.commands: list[list[str]] = []
        p = mock.patch.object(rollout, "sh", side_effect=self.sh)
        p.start()
        self.addCleanup(p.stop)
        self.gh.cli_results[("pr", "create")] = Result(
            0, "https://github.com/example/demo_unit/pull/4\n"
        )
        self.gh.routes[("GET", "repos/example/stub-nix/commits/v1.2.0")] = {"sha": REV}

    def sh(self, cmd: list[str], cwd: Path, **_kwargs) -> str:
        self.commands.append(cmd)
        if cmd[:3] == ["nix", "flake", "update"]:
            (cwd / "flake.lock").write_text(json.dumps(flake_lock(FLAKE, rev=REV)))
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return git(cwd, "status", "--porcelain")
        return ""

    def test_a_rollout_opens_a_pull_request(self):
        code, out, err = run_cli(STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0")
        self.assertEqual(code, 0, err)
        self.assertEqual(
            out.strip(), f"{R}: https://github.com/example/demo_unit/pull/4"
        )
        self.assertIn(["nix", "flake", "update", "stub-nix"], self.commands)
        self.assertIn(
            ["git", "commit", "-q", "-m", "chore(deps): stub-nix v1.2.0"], self.commands
        )
        self.assertIn(
            [
                "git",
                "push",
                "-q",
                "--force",
                "origin",
                "HEAD:refs/heads/standards/stub-nix-v1.2.0",
            ],
            self.commands,
        )
        create = self.gh.cli_calls[0]
        self.assertEqual(create[:2], ("pr", "create"))
        self.assertIn(
            "Rolled out with `stub-nix repo rollout`.\n\nstub-nix v1.2.0", create
        )
        self.assertEqual(
            self.gh.cli_calls[1],
            (
                "pr",
                "merge",
                "-R",
                R,
                "--auto",
                "--squash",
                "https://github.com/example/demo_unit/pull/4",
            ),
        )

    def test_a_lock_short_of_the_release_fails(self):
        self.gh.routes[("GET", "repos/example/stub-nix/commits/v1.2.0")] = {
            "sha": "b" * 40
        }
        code, _, err = run_cli(STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0")
        self.assertEqual(code, 1)
        self.assertIn("its release branch has not reached that release", err)
        self.assertNotIn("push", [c[1] for c in self.commands if c[0] == "git"])

    def test_nothing_changed_is_already_current(self):
        (self.root / "flake.lock").write_text(json.dumps(flake_lock(FLAKE, rev=REV)))
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "lock")
        code, out, err = run_cli(STUB, "repo", "rollout", "--repo", R, "--to", "v1.2.0")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), f"{R}: already current")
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

    def sh(self, cmd: list[str], cwd: Path, **_kwargs) -> str:
        self.commands.append(cmd)
        if cmd[:3] == ["nix", "flake", "update"]:
            (cwd / "flake.lock").write_text(
                '{"version": 7, "root": "root", "nodes": {"root": {}}}'
            )
        if cmd[:3] == ["git", "status", "--porcelain"]:
            return git(cwd, "status", "--porcelain")
        return ""

    def test_the_profile_line_in_kit_changes(self):
        code, out, err = run_cli(
            KIT, "repo", "rollout", "--repo", K, "--profile-to", "github:example/p/v2"
        )
        self.assertEqual(code, 0, err)
        self.assertIn("https://github.com/example/kit-bundle/pull/2", out)
        text = (self.root / "kit/pyproject.toml").read_text()
        self.assertTrue(text.startswith(BUNDLE_PYPROJECT), text)
        self.assertIn('profile = "github:example/p/v2"\n', text)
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
            git(cwd, "update-ref", "refs/remotes/origin/develop", "develop")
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
