"""python/node.py: detection agreeing with lib.node.detect over the same
fixtures, and the command's install, build and watch driven against stub
package managers on PATH.

Run: python3 -I tests/test_node.py <python/> <nix-detect.json> <fixtures/node>

<nix-detect.json> is lib.node.detect's answer for each fixture, as tests/node.nix
writes it: the summary fields, or "error" where it refuses. Standard library
only, and run on every interpreter the products' presets name (lib.node.check),
since a product may import the module in-process.
"""

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

if len(sys.argv) < 5:
    sys.exit(
        "usage: test_node.py <python dir> <nix-detect.json> <fixtures dir> <node-candidates dir>"
    )
sys.path.insert(0, sys.argv.pop(1))
NIX = json.loads(Path(sys.argv.pop(1)).read_text())
FIXTURES = Path(sys.argv.pop(1))
CANDIDATES = Path(sys.argv.pop(1))

import node

# A stub manager: logs `<name> <args>` with the directory it ran in, makes
# node_modules on an install, and on `run watch` prints two lines and exits.
STUB = """#!/bin/sh
echo "$(basename "$0") $* @ $(basename "$PWD")" >> "$STUB_LOG"
case "$1" in
  ci|install) mkdir -p node_modules ;;
  run) if [ "$2" = watch ]; then echo "one"; echo "two"; fi
       if [ -n "$STUB_FAIL" ] && [ "$2" = "$STUB_FAIL" ]; then exit 3; fi ;;
esac
"""


class Detect(unittest.TestCase):
    def test_agrees_with_lib_node_on_every_fixture(self) -> None:
        for name in sorted(NIX):
            with self.subTest(fixture=name):
                try:
                    t = node.detect(FIXTURES / name, name)
                    got: object = t.summary() if t else None
                except node.Refused:
                    got = "error"
                self.assertEqual(got, NIX[name])

    def test_no_package_json_is_no_target(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.assertIsNone(node.detect(d))

    def test_refusals_name_the_fix(self) -> None:
        for name, words in {
            "ambiguous": "delete the lockfile",
            "berry": "pnpm import",
            "bun": "bun lock",
            "mismatch": "regenerate the lock with pnpm",
            "pnpm-derived-unmarked": "run pnpm-to-yarn convert",
            "pnpm-derived-crlf": "is not generated from it",
            "pnpm-derived-stale": "yarn.lock is stale; run pnpm-to-yarn convert",
            "pnpm-derived-packagemanager": "devEngines.packageManager",
        }.items():
            with self.subTest(fixture=name), self.assertRaises(node.Refused) as cm:
                node.detect(FIXTURES / name, name)
            self.assertIn(words, str(cm.exception))

    def test_a_derived_yarn_lock_installs_with_the_pnpm_lock(self) -> None:
        """A yarn.lock whose marker names the pnpm lock's sha256 is the pnpm
        lock's derivation: pnpm installs it, and yarn.lock is ignored."""
        for name in ("pnpm-derived", "pnpm-derived-devengines"):
            with self.subTest(fixture=name):
                t = node.detect(FIXTURES / name, name)
                self.assertEqual((t.manager, t.lock_name), ("pnpm", "pnpm-lock.yaml"))

    def test_the_marker_reads_as_pnpm_to_yarn_writes_it(self) -> None:
        import pnpm_to_yarn

        text = f"# yarn lockfile v1\n{pnpm_to_yarn.marker_line('ab' * 32)}\n"
        m = node.DERIVED_MARKER.search(text)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(1), pnpm_to_yarn.marker_sha(text))

    def test_devengines_list_form_takes_the_first(self) -> None:
        d = node.declared_manager(
            {"devEngines": {"packageManager": [{"name": "pnpm", "version": "^11"}]}}
        )
        self.assertEqual(
            (d.name, d.major, d.via), ("pnpm", "11", "devEngines.packageManager")
        )

    def test_package_manager_wins_over_devengines(self) -> None:
        d = node.declared_manager(
            {
                "packageManager": "yarn@1.22.22",
                "devEngines": {"packageManager": {"name": "pnpm"}},
            }
        )
        self.assertEqual((d.name, d.version), ("yarn", "1.22.22"))

    def test_pnpm_importers_skip_the_env_document(self) -> None:
        lock = FIXTURES / "pnpm-workspace" / "pnpm-lock.yaml"
        self.assertIn("---", lock.read_text())
        self.assertEqual(node.pnpm_importers(lock), [".", "types"])

    def test_pnpm_importers_in_double_quotes(self) -> None:
        """A YAML formatter's double quotes read as pnpm's single ones."""
        with tempfile.TemporaryDirectory() as tmp:
            lock = Path(tmp) / "pnpm-lock.yaml"
            lock.write_text(
                'lockfileVersion: "9.0"\n\nimporters:\n  .:\n    dependencies: {}\n'
                "  \"packages/a\":\n    dependencies: {}\n  'packages/b':\n"
                "    dependencies: {}\n"
            )
            self.assertEqual(
                node.pnpm_importers(lock), [".", "packages/a", "packages/b"]
            )


class Candidates(unittest.TestCase):
    """lib.node.candidates over tests/fixtures/node-candidates, against the
    answers the Nix check reads from the same expected.json."""

    EXPECTED = json.loads((CANDIDATES / "expected.json").read_text())

    def keys(self, **layout: object) -> list[str]:
        roots = [("app", CANDIDATES / "app"), ("plain", CANDIDATES / "plain")]
        return [
            k for k, _ in node.candidates(roots, exclude=["app/docs-site"], **layout)
        ]

    def test_levels_1(self) -> None:
        self.assertEqual(self.keys(levels=1), self.EXPECTED["levels1"])

    def test_levels_2(self) -> None:
        self.assertEqual(self.keys(levels=2), self.EXPECTED["levels2"])

    def test_lock_files_narrowed(self) -> None:
        self.assertEqual(
            self.keys(levels=2, lock_files=["pnpm-lock.yaml", "yarn.lock"]),
            self.EXPECTED["levels2PnpmYarn"],
        )

    def test_a_root_without_a_manifest_searches_nothing(self) -> None:
        self.assertFalse([k for k in self.keys(levels=2) if k.startswith("plain")])

    def test_each_candidate_is_the_directory_it_names(self) -> None:
        found = dict(node.candidates([("app", CANDIDATES / "app")], levels=2))
        self.assertEqual(
            found["app/tools/panel"], CANDIDATES / "app" / "tools" / "panel"
        )


class Discover(unittest.TestCase):
    """lib.node.discover over the yarn-workspace fixture, as tests/node.nix
    asserts it."""

    def test_targets_covered_and_lockless(self) -> None:
        root = FIXTURES / "yarn-workspace"
        keys = [".", "frontend", "packages/a", "e2e", "tools", "missing"]
        d = node.discover([(k, root if k == "." else root / k) for k in keys])
        self.assertEqual([t.key for t in d.targets], [".", "e2e"])
        self.assertEqual(
            [(c.key, c.root) for c in d.covered],
            [("frontend", "."), ("packages/a", ".")],
        )
        self.assertEqual([t.key for t in d.lockless], ["tools"])


class Command(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        for name in ("npm", "pnpm", "yarn"):
            p = bin_dir / name
            p.write_text(STUB)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        self.log = self.tmp / "log"
        self.log.touch()
        self.env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
            "STUB_LOG": str(self.log),
        }
        self.root = self.tmp / "repo"
        self.root.mkdir()
        self.targets: list[dict[str, str]] = []

    def add(self, fixture: str, key: str | None = None) -> Path:
        key = key or fixture
        shutil.copytree(FIXTURES / fixture, self.root / key)
        # The fixtures come from the store, read-only.
        for d, _dirs, files in os.walk(self.root / key):
            os.chmod(d, 0o755)
            for f in files:
                os.chmod(os.path.join(d, f), 0o644)
        self.targets.append({"key": key, "path": str(self.root / key)})
        return self.root / key

    def run_cli(self, *argv: str, ci: str = "") -> tuple[int, str, str]:
        spec = self.tmp / "targets.json"
        spec.write_text(json.dumps(self.targets))
        out, err = io.StringIO(), io.StringIO()
        env = {**self.env, "STUB_CI": ci}
        with (
            unittest.mock.patch.dict(os.environ, env),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = node.main(
                list(argv), label="stub-nix", targets=str(spec), ci_var="STUB_CI"
            )
        return code, out.getvalue(), err.getvalue()

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def test_each_manager_installs_frozen(self) -> None:
        for f in ("npm", "pnpm", "yarn"):
            self.add(f)
        code, _, _ = self.run_cli("install")
        self.assertEqual(code, 0)
        self.assertEqual(
            sorted(self.calls()),
            [
                "npm ci @ npm",
                "pnpm install --frozen-lockfile @ pnpm",
                "yarn install --frozen-lockfile @ yarn",
            ],
        )

    def test_an_unchanged_target_is_not_installed_again(self) -> None:
        path = self.add("pnpm-workspace")
        self.run_cli("install")
        self.run_cli("install")
        self.assertEqual(len(self.calls()), 1)
        # A member's package.json is part of what the install read.
        (path / "types" / "package.json").write_text(
            '{"name": "@fixture/types", "version": "2.0.0"}'
        )
        self.run_cli("install")
        self.assertEqual(len(self.calls()), 2)
        self.run_cli("install", "--force")
        self.assertEqual(len(self.calls()), 3)

    def test_a_linked_node_modules_is_left_alone(self) -> None:
        # Another shell linked a read-only tree there: npm ci would fail on it.
        path = self.add("npm")
        store = self.tmp / "store-node-modules"
        store.mkdir()
        (path / "node_modules").symlink_to(store)
        code, _, err = self.run_cli("install")
        self.assertEqual((code, self.calls()), (0, []))
        self.assertIn("node_modules is a link", err)
        self.assertEqual(list(store.iterdir()), [])

    def test_ci_mode_installs_nothing(self) -> None:
        self.add("npm")
        code, _, _ = self.run_cli("install", ci="1")
        self.assertEqual((code, self.calls()), (0, []))

    def test_lockless_with_dependencies_fails_and_installs_nothing(self) -> None:
        self.add("lockless")
        self.add("no-deps")
        code, _, err = self.run_cli("install")
        self.assertEqual((code, self.calls()), (1, []))
        self.assertIn("lockless has dependencies and no lockfile", err)

    def test_lockless_tooling_that_builds_nothing_is_skipped(self) -> None:
        # A third-party addon's lint tooling: dependencies, no lockfile, no build.
        tooling = self.root / "tooling"
        tooling.mkdir()
        (tooling / "package.json").write_text('{"dependencies": {"eslint": "^10.5.0"}}')
        self.targets.append({"key": "tooling", "path": str(tooling)})
        code, _, err = self.run_cli("install")
        self.assertEqual((code, self.calls(), err), (0, [], ""))

    def test_a_refused_target_does_not_stop_the_others(self) -> None:
        self.add("ambiguous")
        self.add("yarn")
        code, _, err = self.run_cli("install")
        self.assertEqual(code, 1)
        self.assertEqual(self.calls(), ["yarn install --frozen-lockfile @ yarn"])
        self.assertIn("ambiguous has package-lock.json and yarn.lock", err)

    def test_build_runs_only_build_scripts(self) -> None:
        self.add("npm")
        self.add("no-build")
        code, _, _ = self.run_cli("build")
        self.assertEqual((code, self.calls()), (0, ["npm run build @ npm"]))

    def test_a_root_without_build_builds_its_members(self) -> None:
        self.add("yarn-workspace", "ws")
        code, _, _ = self.run_cli("build")
        self.assertEqual((code, self.calls()), (0, ["yarn run build @ frontend"]))

    def test_build_fails_when_a_script_does(self) -> None:
        self.add("pnpm")
        self.env["STUB_FAIL"] = "build"
        code, _, err = self.run_cli("build")
        self.assertEqual(code, 1)
        self.assertIn("pnpm: build failed (exit 3)", err)

    def test_named_targets_only_and_unknown_names_refused(self) -> None:
        self.add("npm")
        self.add("yarn")
        self.run_cli("build", "yarn")
        self.assertEqual(self.calls(), ["yarn run build @ yarn"])
        code, _, err = self.run_cli("build", "nope")
        self.assertEqual(code, 2)
        self.assertIn("no such target: nope", err)

    def test_watch_prefixes_each_line_with_its_key(self) -> None:
        self.add("pnpm-workspace", "ws")
        self.add("npm")
        code, out, _ = self.run_cli("watch")
        self.assertEqual(code, 0)
        self.assertEqual(out.splitlines(), ["[ws] one", "[ws] two"])

    def test_list(self) -> None:
        self.add("pnpm-workspace", "ws")
        code, out, _ = self.run_cli("list", "--json")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["ws"]["members"], ["types"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
