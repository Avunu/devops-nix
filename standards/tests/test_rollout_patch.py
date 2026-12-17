"""``<cli> ci verify-rollout-patch`` and ``ci rollout-contract``: what a release-driven
rollout's publish job may push (DESIGN §8.1, §16.B).

Each case plans a rollout the way the plan job does (``flake.lock`` moved to the tag,
``sync --write``, everything staged, ``git diff --cached --binary``), optionally forges
the result, and checks the decision verify reaches on the base checkout."""

import base64
import copy
import dataclasses
import hashlib
import json
import os
import subprocess
import tempfile
import types
import unittest
from collections.abc import Callable
from pathlib import Path

from stub_nix_tools.product import PRODUCT as STUB
from support.checkouts import CheckoutCase

from standards_core.ci import rolloutpatch
from standards_core.ci.relock import Verification
from standards_core.common import github, repoconfig
from standards_core.testing.fakes import FakeGitHub, git, run_cli

R = "example/demo_unit"
TAG = f"v{STUB.identity.version}"
REV = "a" * 40
TS = "c" * 40
OTHER = "e" * 40
NIXPKGS = {
    "locked": {
        "type": "github",
        "owner": "NixOS",
        "repo": "nixpkgs",
        "rev": "9" * 40,
        "narHash": "sha256-n",
    },
    "original": {
        "type": "github",
        "owner": "NixOS",
        "repo": "nixpkgs",
        "ref": "nixos-unstable",
    },
}
# stub-nix's own flake.lock at the tag.
ENGINE_LOCK: dict = {
    "nodes": {"nixpkgs": NIXPKGS, "root": {"inputs": {"nixpkgs": "nixpkgs"}}},
    "root": "root",
    "version": 7,
}


def lock_at(rev: str, *, original_ref: str = "release") -> dict:
    """The checkout's flake.lock: stub-nix at ``rev`` with its own nixpkgs, which the
    root's nixpkgs follows."""
    return {
        "nodes": {
            "nixpkgs_2": copy.deepcopy(NIXPKGS),
            "root": {
                "inputs": {"nixpkgs": ["stub-nix", "nixpkgs"], "stub-nix": "stub-nix"}
            },
            "stub-nix": {
                "inputs": {"nixpkgs": "nixpkgs_2"},
                "locked": {
                    "type": "github",
                    "owner": "example",
                    "repo": "stub-nix",
                    "rev": rev,
                    "narHash": "sha256-x",
                },
                "original": {
                    "type": "github",
                    "owner": "example",
                    "repo": "stub-nix",
                    "ref": original_ref,
                },
            },
        },
        "root": "root",
        "version": 7,
    }


def lock_text(rev: str, **kwargs) -> str:
    return json.dumps(lock_at(rev, **kwargs), indent=2) + "\n"


def problems(base: dict, new: dict, product=STUB, engine_lock=None) -> list[str]:
    return rolloutpatch.flake_lock_problems(
        product, json.dumps(base), json.dumps(new), TS, engine_lock or ENGINE_LOCK
    )


class VerifyCase(CheckoutCase):
    def setUp(self) -> None:
        super().setUp()
        self.gh = FakeGitHub()
        previous = github.use(self.gh)
        self.addCleanup(github.use, previous)
        self.engine_lock(TS, ENGINE_LOCK)
        self.synced()
        self.write("flake.lock", lock_text(REV))
        # An older release's render, which the tag's sync rewrites.
        self.write(".editorconfig", self.read(".editorconfig") + "# an older render\n")
        self.commit("older")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        self._out = tempfile.TemporaryDirectory()
        self.addCleanup(self._out.cleanup)
        self.out = Path(self._out.name)

    def engine_lock(self, rev: str, lock: dict) -> None:
        content = base64.b64encode(json.dumps(lock).encode()).decode()
        endpoint = f"repos/example/stub-nix/contents/flake.lock?ref={rev}"
        self.gh.routes[("GET", endpoint)] = {"content": content}

    def plan(
        self, forge: Callable[[], None] | None = None, *, rev: str = TS, **lock
    ) -> Path:
        """The plan job's patch: the lock moved to ``rev``, sync, then ``forge``; the
        checkout is put back at the base afterwards."""
        self.write("flake.lock", lock_text(rev, **lock))
        code, _, err = self.fn("sync", "--write")
        self.assertEqual(code, 0, err)
        if forge:
            forge()
        git(self.root, "add", "-A")
        patch = subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "diff",
                "--cached",
                "--binary",
                "--full-index",
                self.base,
            ],
            capture_output=True,
            check=True,
        ).stdout
        git(self.root, "reset", "-q", "--hard", self.base)
        git(self.root, "clean", "-fdq")
        path = self.out / "patch"
        path.write_bytes(patch)
        return path

    def verify(
        self, patch: Path, *, base: str | None = None, product=None, **flags: str
    ) -> dict:
        out = self.out / "decision.json"
        argv = [
            "ci",
            "verify-rollout-patch",
            "--repo",
            R,
            "--base-sha",
            base or self.base,
            "--tag",
            TAG,
            "--tag-sha",
            TS,
            "--patch",
            str(patch),
            "--worktree",
            str(self.root),
            "--out",
            str(out),
        ]
        for flag, value in flags.items():
            argv += [f"--{flag.replace('_', '-')}", value]
        code, stdout, err = run_cli(product or self.product, *argv)
        self.assertEqual(code, 0, stdout + err)
        doc = json.loads(out.read_text())
        # Verify leaves the checkout as it found it: at the base, with no worktree of
        # its own.
        self.assertEqual(git(self.root, "rev-parse", "HEAD").strip(), base or self.base)
        self.assertEqual(git(self.root, "status", "--porcelain"), "")
        self.assertEqual(len(git(self.root, "worktree", "list").splitlines()), 1)
        return doc

    def assertDecision(self, doc: dict, decision: str, reason: str = "") -> None:
        self.assertEqual(doc["decision"], decision, doc["reasons"])
        if reason:
            self.assertTrue(any(reason in r for r in doc["reasons"]), doc["reasons"])


class TestPublish(VerifyCase):
    def test_the_release_render_publishes(self):
        patch = self.plan()
        self.assertIn(b".editorconfig", patch.read_bytes())
        out = self.out / "github_output"
        os.environ["GITHUB_OUTPUT"] = str(out)
        self.addCleanup(os.environ.pop, "GITHUB_OUTPUT", None)
        doc = self.verify(patch)
        self.assertDecision(doc, "publish")
        self.assertEqual(doc["reasons"], [])
        self.assertEqual(doc["branch"], "standards/stub-nix")
        self.assertEqual(doc["title"], f"chore(deps): stub-nix {TAG}")
        self.assertIn(TS[:12], doc["body"])
        self.assertIn("on `develop`", doc["body"])
        self.assertEqual(doc["merge_method"], "squash")
        self.assertFalse(doc["automerge"], "the branch rules require no gate here")
        self.assertEqual(doc["legacy_prs"], [])
        self.assertEqual(
            doc["patch_sha256"], hashlib.sha256(patch.read_bytes()).hexdigest()
        )
        # tree_id is what the publish job re-derives: the patch applied to the base in
        # an index.
        env = {**os.environ, "GIT_INDEX_FILE": str(self.out / "index")}
        root = str(self.root)
        subprocess.run(["git", "-C", root, "read-tree", self.base], env=env, check=True)
        subprocess.run(
            ["git", "-C", root, "apply", "--cached", str(patch)], env=env, check=True
        )
        tree = subprocess.run(
            ["git", "-C", root, "write-tree"],
            env=env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        self.assertEqual(doc["tree_id"], tree)
        self.assertEqual(
            out.read_text().splitlines(),
            [
                "decision=publish",
                f"tree_id={tree}",
                f"patch_sha256={doc['patch_sha256']}",
            ],
        )

    def test_automerge_when_the_gates_protect_the_branch(self):
        rc = repoconfig.load(STUB, self.root)
        self.gh.routes[("GET", f"repos/{R}/rules/branches/{rc.integration}")] = [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [
                        {"context": f"ci / {g}"} for g in rc.gates
                    ]
                },
            }
        ]
        self.gh.routes[("GET", f"repos/{R}/pulls?state=open&per_page=100")] = [
            {
                "number": 7,
                "head": {"ref": "standards/stub-nix-v1.2.0", "repo": {"full_name": R}},
            },
            {
                "number": 8,
                "head": {
                    "ref": "standards/stub-nix-v1.2.0",
                    "repo": {"full_name": "fork/x"},
                },
            },
            {
                "number": 9,
                "head": {"ref": "dependabot/nix/x", "repo": {"full_name": R}},
            },
        ]
        doc = self.verify(self.plan())
        self.assertDecision(doc, "publish")
        self.assertTrue(doc["automerge"])
        self.assertEqual(doc["legacy_prs"], [7])
        self.assertEqual(self.gh.writes(), [], "verify makes no write call")

    def test_an_empty_patch_is_noop(self):
        path = self.out / "empty.patch"
        path.write_bytes(b"")
        doc = self.verify(path)
        self.assertDecision(doc, "noop")
        self.assertEqual(doc["legacy_prs"], [])

    def test_the_engine_lock_from_a_file(self):
        """``--engine-lock`` (``--<engine>-lock`` through ``ci.arg_aliases``) stands in
        for the engine's flake.lock read from GitHub."""
        self.gh.routes.clear()
        path = self.out / "engine.lock"
        path.write_text(json.dumps(ENGINE_LOCK))
        self.assertDecision(self.verify(self.plan(), engine_lock=str(path)), "publish")
        product = dataclasses.replace(
            STUB,
            ci=dataclasses.replace(
                STUB.ci, arg_aliases={"--stub-nix-lock": "--engine-lock"}
            ),
        )
        self.assertDecision(
            self.verify(self.plan(), product=product, stub_nix_lock=str(path)),
            "publish",
        )

    def test_a_move_of_original_the_product_allows(self):
        """The base follows a branch that no longer moves; the product's
        ``ci.rollout_original_move`` lets the lock's ``original`` move to ``release``."""
        self.write("flake.lock", lock_text(REV, original_ref="release-1"))
        self.commit("frozen")
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        patch = self.plan()
        self.assertDecision(self.verify(patch), "reject", "original")
        product = dataclasses.replace(
            STUB,
            ci=dataclasses.replace(
                STUB.ci,
                rollout_original_move=lambda base, new: (
                    base.get("ref") == "release-1" and new == {**base, "ref": "release"}
                ),
            ),
        )
        self.assertDecision(self.verify(patch, product=product), "publish")

    def test_rollout_contract(self):
        code, out, _ = run_cli(STUB, "ci", "rollout-contract")
        self.assertEqual((code, out.strip()), (0, "1"))


def _uv_rules(verdict: Verification, seen: list) -> Callable:
    def rules(review: rolloutpatch.LockReview) -> Verification:
        seen.append(review)
        return verdict

    return rules


class TestLockRules(VerifyCase):
    """``ci.rollout_lock_paths`` and ``ci.rollout_lock_rules``: a lock file's content
    comes from the plan only where the product judges it."""

    def relock(self) -> None:
        self.write("tools/uv.lock", self.read("tools/uv.lock") + "\n# relocked\n")

    def rules_product(self, verdict: Verification, seen: list):
        return dataclasses.replace(
            STUB,
            ci=dataclasses.replace(
                STUB.ci,
                rollout_lock_paths=("tools/uv.lock",),
                rollout_lock_rules=_uv_rules(verdict, seen),
            ),
        )

    def test_without_rules_a_lock_change_is_rejected(self):
        doc = self.verify(self.plan(self.relock))
        self.assertDecision(doc, "reject", "tools/uv.lock: changed, but")

    def test_the_rules_see_the_change_and_the_base(self):
        seen: list = []
        doc = self.verify(
            self.plan(self.relock), product=self.rules_product(Verification(), seen)
        )
        self.assertDecision(doc, "publish")
        (review,) = seen
        self.assertEqual(review.tag_sha, TS)
        self.assertEqual(review.base_sha, self.base)
        self.assertEqual(set(review.changes), {"tools/uv.lock"})
        self.assertTrue(review.changes["tools/uv.lock"].endswith(b"# relocked\n"))
        self.assertEqual(set(review.base), {"tools/uv.lock"})
        self.assertEqual(review.rc.integration, "develop")

    def test_a_review_reason_goes_to_a_person_as_code(self):
        reason = "tools/uv.lock adds x](https://phish.example) @org/everyone `y`"
        doc = self.verify(
            self.plan(self.relock),
            product=self.rules_product(Verification(reviews=[reason]), []),
        )
        self.assertDecision(doc, "needs-review", "tools/uv.lock adds")
        self.assertFalse(doc["automerge"])
        line = next(x for x in doc["body"].splitlines() if "phish" in x)
        self.assertEqual(
            line, "- `tools/uv.lock adds x](https://phish.example) @org/everyone 'y'`"
        )

    def test_a_reject_reason_rejects(self):
        doc = self.verify(
            self.plan(self.relock),
            product=self.rules_product(
                Verification(rejects=["tools/uv.lock: evil"]), []
            ),
        )
        self.assertDecision(doc, "reject", "tools/uv.lock: evil")


class TestReject(VerifyCase):
    def test_an_edit_the_render_does_not_make(self):
        def forge():
            path = ".github/workflows/ci.yml"
            self.write(path, self.read(path) + "# and a step of my own\n")

        self.assertDecision(
            self.verify(self.plan(forge)),
            "reject",
            ".github/workflows/ci.yml: changed, but",
        )

    def test_a_rendered_file_with_more_in_it(self):
        def forge():
            self.write(".editorconfig", self.read(".editorconfig") + "[evil]\n")

        self.assertDecision(
            self.verify(self.plan(forge)), "reject", ".editorconfig: differs from"
        )

    def test_a_new_workflow(self):
        self.assertDecision(
            self.verify(
                self.plan(lambda: self.write(".github/workflows/x.yml", "on: push\n"))
            ),
            "reject",
            ".github/workflows/x.yml: changed, but",
        )

    def test_a_pyproject_edit(self):
        def forge():
            self.write(
                "pyproject.toml",
                self.read("pyproject.toml").replace(
                    "dependencies = []", 'dependencies = ["evil"]'
                ),
            )

        self.assertDecision(self.verify(self.plan(forge)), "reject", "pyproject.toml")

    def test_a_deleted_file(self):
        self.assertDecision(
            self.verify(
                self.plan(lambda: (self.root / "demo_unit/__init__.py").unlink())
            ),
            "reject",
            "demo_unit/__init__.py",
        )

    def test_a_render_left_out(self):
        def forge():
            git(self.root, "checkout", self.base, "--", ".editorconfig")

        self.assertDecision(
            self.verify(self.plan(forge)),
            "reject",
            ".editorconfig: TAG's sync changes it".replace("TAG", TAG),
        )

    def test_a_symlink(self):
        self.assertDecision(
            self.verify(
                self.plan(lambda: (self.root / "evil").symlink_to("/etc/passwd"))
            ),
            "reject",
            "mode 120000",
        )

    def test_a_mode_change(self):
        self.assertDecision(
            self.verify(
                self.plan(lambda: (self.root / "demo_unit/__init__.py").chmod(0o755))
            ),
            "reject",
            "mode",
        )

    def test_an_engine_input_not_at_the_tag(self):
        def forge():
            lock = lock_at(TS)
            lock["nodes"]["nixpkgs_2"]["locked"]["rev"] = "8" * 40
            self.write("flake.lock", json.dumps(lock))

        self.assertDecision(self.verify(self.plan(forge)), "reject", "stub-nix/nixpkgs")

    def test_a_local_region_edit(self):
        def forge():
            marker = "# stub-nix:local-begin inputs\n"
            text = self.read("flake.nix")
            self.assertIn(marker, text)
            self.write(
                "flake.nix", text.replace(marker, marker + '    evil.url = "x";\n')
            )

        self.assertDecision(self.verify(self.plan(forge)), "reject", "flake.nix")

    def test_the_wrong_tag_sha(self):
        self.engine_lock(OTHER, ENGINE_LOCK)
        doc = self.verify(self.plan(rev=OTHER))
        self.assertDecision(doc, "reject", f"not github:example/stub-nix at {TS}")

    def test_a_base_mismatch(self):
        patch = self.plan()
        old = self.base
        self.write("README-extra.md", "moved on\n")
        self.commit()
        self.base = git(self.root, "rev-parse", "HEAD").strip()
        out = self.out / "decision.json"
        code, _, err = self.fn(
            "ci", "verify-rollout-patch", "--repo", R, "--base-sha", old,
            "--tag", TAG, "--tag-sha", TS, "--patch", str(patch),
            "--worktree", str(self.root), "--out", str(out),
        )  # fmt: skip
        self.assertEqual(code, 0, err)
        doc = json.loads(out.read_text())
        self.assertDecision(doc, "reject", "not the base")
        self.assertEqual(doc["legacy_prs"], [])
        self.assertFalse(doc["automerge"])
        self.assertIn("on `develop`", doc["body"])

    def test_a_patch_that_does_not_apply(self):
        path = self.out / "bad.patch"
        path.write_bytes(
            b"diff --git a/nope b/nope\n--- a/nope\n+++ b/nope\n@@ -1 +1 @@\n-a\n+b\n"
        )
        self.assertDecision(self.verify(path), "reject", "does not apply")

    def test_a_rename_header(self):
        path = self.out / "rename.patch"
        path.write_bytes(
            b"diff --git a/x b/y\nsimilarity index 100%\nrename from x\nrename to y\n"
        )
        self.assertDecision(self.verify(path), "reject", "renames")

    def test_tools_from_another_release(self):
        product = dataclasses.replace(
            STUB, identity=dataclasses.replace(STUB.identity, version="0.0.1")
        )
        self.assertDecision(
            self.verify(self.plan(), product=product), "reject", "not " + TAG
        )

    def test_bad_arguments_are_exit_2(self):
        code, _, _ = self.fn(
            "ci", "verify-rollout-patch", "--repo", R, "--base-sha", "main",
            "--tag", TAG, "--tag-sha", TS, "--patch", "p", "--worktree", ".",
            "--out", "o",
        )  # fmt: skip
        self.assertEqual(code, 2)


class TestFlakeLock(unittest.TestCase):
    """The flake.lock rule on its own."""

    def test_the_tag_s_lock_is_clean(self):
        self.assertEqual(problems(lock_at(REV), lock_at(TS)), [])

    def test_root_inputs_must_match_the_base(self):
        lock = lock_at(TS)
        lock["nodes"]["root"]["inputs"]["evil"] = "evil"
        lock["nodes"]["evil"] = {
            "locked": {"type": "github", "owner": "e", "repo": "e", "rev": "1" * 40}
        }
        found = problems(lock_at(REV), lock)
        self.assertTrue(any("root inputs" in p for p in found), found)

    def test_a_root_input_must_stay_the_base_s(self):
        base, new = lock_at(REV), lock_at(TS)
        for lock in (base, new):
            lock["nodes"]["root"]["inputs"]["profile"] = "profile"
            lock["nodes"]["profile"] = copy.deepcopy(NIXPKGS)
        self.assertEqual(problems(base, new), [])
        new["nodes"]["profile"]["locked"]["rev"] = "6" * 40
        found = problems(base, new)
        self.assertTrue(any("root input profile" in p for p in found), found)

    def test_renumbered_nodes_are_the_same(self):
        base, new = lock_at(REV), lock_at(TS)
        for lock in (base, new):
            lock["nodes"]["root"]["inputs"]["profile"] = "profile"
            lock["nodes"]["profile"] = copy.deepcopy(NIXPKGS)
        new["nodes"]["profile_2"] = new["nodes"].pop("profile")
        new["nodes"]["root"]["inputs"]["profile"] = "profile_2"
        self.assertEqual(problems(base, new), [])

    def test_unreachable_node(self):
        lock = lock_at(TS)
        lock["nodes"]["stray"] = {"locked": {"type": "path", "path": "/"}}
        found = problems(lock_at(REV), lock)
        self.assertTrue(any("stray" in p for p in found), found)

    def test_another_engine_repository(self):
        lock = lock_at(TS)
        lock["nodes"]["stub-nix"]["locked"]["owner"] = "evil"
        found = problems(lock_at(REV), lock)
        self.assertTrue(any("not github:example/stub-nix" in p for p in found), found)

    def test_original_moves_only_as_the_product_allows(self):
        def lock_on(ref: str, rev: str, **original: str) -> dict:
            lock = lock_at(rev, original_ref=ref)
            lock["nodes"]["stub-nix"]["original"].update(original)
            return lock

        product = dataclasses.replace(
            STUB,
            ci=dataclasses.replace(
                STUB.ci,
                rollout_original_move=lambda base, new: (
                    base.get("ref") == "frozen" and new == {**base, "ref": "release"}
                ),
            ),
        )

        def original(base: dict, new: dict, prod=product) -> list[str]:
            return [p for p in problems(base, new, prod) if "original" in p]

        self.assertEqual(original(lock_on("frozen", REV), lock_on("release", TS)), [])
        self.assertTrue(
            original(lock_on("frozen", REV), lock_on("release", TS), STUB),
            "the core allows no move by default",
        )
        for base, new in (
            (lock_on("frozen", REV), lock_on("main", TS)),
            (lock_on("release", REV), lock_on("frozen", TS)),
            (lock_on("frozen", REV), lock_on("release", TS, dir="x")),
        ):
            with self.subTest(base=base["nodes"]["stub-nix"]["original"]):
                self.assertTrue(original(base, new))

    def test_a_follows_the_base_had_is_kept(self):
        base, new = lock_at(REV), lock_at(TS)
        for lock in (base, new):
            lock["nodes"]["stub-nix"]["inputs"]["nixpkgs"] = ["nixpkgs"]
            del lock["nodes"]["nixpkgs_2"]
            lock["nodes"]["root"]["inputs"]["nixpkgs"] = "nixpkgs"
            lock["nodes"]["nixpkgs"] = copy.deepcopy(NIXPKGS)
        self.assertEqual(problems(base, new), [])
        new["nodes"]["stub-nix"]["inputs"]["nixpkgs"] = ["stub-nix"]
        found = problems(base, new)
        self.assertTrue(any("follows" in p for p in found), found)

    def test_a_lock_of_shared_nodes_is_bounded(self):
        """Forty nodes that each name the next twice are a tree of 2**40 paths:
        refused, quickly."""

        def diamond() -> dict:
            nodes = {
                f"n{i}": {"inputs": {"a": f"n{i + 1}", "b": f"n{i + 1}"}, "locked": {}}
                for i in range(40)
            }
            nodes["n40"] = {"locked": {}}
            return nodes

        new = lock_at(TS)
        new["nodes"].update(diamond())
        new["nodes"]["stub-nix"]["inputs"]["nixpkgs"] = "n0"
        del new["nodes"]["nixpkgs_2"]
        own = copy.deepcopy(ENGINE_LOCK)
        own["nodes"].update(diamond())
        own["nodes"]["root"]["inputs"]["nixpkgs"] = "n0"
        found = problems(lock_at(REV), new, engine_lock=own)
        self.assertTrue(any("too large" in p for p in found), found)


class TestPieces(unittest.TestCase):
    def test_paths(self):
        for path in (
            "/etc/passwd",
            "../x",
            "a/../b",
            "a/.git/config",
            ".GIT/hooks/x",
            "a\nb",
        ):
            self.assertIsNotNone(rolloutpatch.path_problem(path), path)
        self.assertIsNone(rolloutpatch.path_problem(".github/workflows/ci.yml"))

    def test_headers(self):
        self.assertEqual(
            rolloutpatch.header_problems(
                b"new file mode 100755\nold mode 100644\nnew mode 100755\n"
            ),
            [
                "the patch creates a file with mode 100755",
                "the patch changes a file mode",
            ],
        )

    def test_a_seed_is_only_created(self):
        self.assertEqual(rolloutpatch.second_line(STUB, "x", "seed", None, "a"), [])
        self.assertEqual(
            rolloutpatch.second_line(STUB, "x", "seed", "a", "b"),
            ["x: changes a seed file, which sync only ever creates"],
        )

    def test_a_region_stays(self):
        before = "a\n# stub-nix:local-begin r\nmine\n# stub-nix:local-end r\n"
        self.assertEqual(
            rolloutpatch.second_line(STUB, "x", "whole", before, "b\n" + before), []
        )
        self.assertEqual(
            rolloutpatch.second_line(
                STUB, "x", "whole", before, before.replace("mine", "theirs")
            ),
            ["x: changes the stub-nix:local region 'r'"],
        )

    def test_outside_a_sentinel_block_the_text_stays(self):
        """Without absorb or claims, sync never touches the text outside a block."""
        block = "# >>> stub-nix: b (managed) >>>\n{}\n# <<< stub-nix: b (managed) <<<\n"
        before = "keep\n/.venv\n" + block.format("/.venv")
        line = rolloutpatch.second_line
        self.assertEqual(line(STUB, "x", "sentinel", before, before), [])
        # The block's body may change.
        after = "keep\n/.venv\n" + block.format("/.venv\n/dist")
        self.assertEqual(line(STUB, "x", "sentinel", before, after), [])
        for changed in ("keep\n" + block.format("/.venv"), "evil\n" + before):
            with self.subTest(changed=changed):
                self.assertEqual(
                    line(STUB, "x", "sentinel", before, changed),
                    ["x: changes text outside its managed blocks"],
                )

    def test_absorb_or_claims_may_only_remove_lines_outside(self):
        block = "# >>> stub-nix: b (managed) >>>\n{}\n# <<< stub-nix: b (managed) <<<\n"
        before = "keep\n/.venv\n" + block.format("/.venv")
        line = rolloutpatch.second_line
        # A line the block now holds goes (absorb).
        after = "keep\n" + block.format("/.venv\n/dist")
        self.assertEqual(line(STUB, "x", "sentinel", before, after, True), [])
        self.assertEqual(
            line(STUB, "x", "sentinel", before, "evil\n" + before, True),
            ["x: changes text outside its managed blocks"],
        )

    def test_which_entries_remove_lines(self):
        def entry(strategy, **kw):
            return types.SimpleNamespace(strategy=strategy, **kw)

        removes = rolloutpatch.removes_lines
        self.assertTrue(removes(entry("sentinel", absorb=True, claims=None)))
        self.assertTrue(removes(entry("sentinel", absorb=False, claims="inputs")))
        self.assertFalse(removes(entry("sentinel", absorb=False, claims=None)))
        self.assertFalse(removes(entry("blocks", absorb=True, claims="inputs")))
        self.assertFalse(removes(None))

    def test_a_blocks_file_uses_the_product_s_markers(self):
        product = dataclasses.replace(
            STUB,
            ci=dataclasses.replace(
                STUB.ci, rollout_block_markers=(("# >>> mine", "# <<< mine"),)
            ),
        )
        before = "keep\ndrop\n# >>> mine\nold\n# <<< mine\n"
        after = "keep\ndrop\n# >>> mine\nnew\n# <<< mine\n"
        line = rolloutpatch.second_line
        self.assertEqual(line(product, "x", "blocks", before, after), [])
        for changed in ("evil\n" + after, after.replace("drop\n", "")):
            with self.subTest(changed=changed):
                self.assertEqual(
                    line(product, "x", "blocks", before, changed),
                    ["x: changes text outside its managed blocks"],
                )

    def test_code_span(self):
        self.assertEqual(rolloutpatch.code_span("a `b`\nc"), "`a 'b' c`")
        self.assertEqual(rolloutpatch.code_span(""), "")


class TestProductRules(unittest.TestCase):
    def test_lock_paths_and_rules_go_together(self):
        with self.assertRaisesRegex(ValueError, "must be set together"):
            dataclasses.replace(
                STUB,
                ci=dataclasses.replace(STUB.ci, rollout_lock_paths=("tools/uv.lock",)),
            )

    def test_lock_paths_are_relative_globs_outside_github(self):
        for glob in ("flake.lock", "/abs", "../x", ".github/x.lock", "a//b"):
            with self.subTest(glob=glob), self.assertRaisesRegex(ValueError, glob):
                dataclasses.replace(
                    STUB,
                    ci=dataclasses.replace(
                        STUB.ci,
                        rollout_lock_paths=(glob,),
                        rollout_lock_rules=lambda review: Verification(),
                    ),
                )
