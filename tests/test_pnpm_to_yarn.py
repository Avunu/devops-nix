"""python/pnpm_to_yarn.py: peer stripping, the pnpm and yarn readers, the cleanup,
the gate's failure kinds, the marker, the refusals and the check's exit codes.

Most of it needs neither node nor the network: a conversion runs a stub `node`
that prints a fixed lockgraph text, and --verify-install runs a stub `yarn`.
The classes at the end run the pinned lockgraph and node over the tiny fixture,
and are skipped unless PNPM_TO_YARN_LOCKGRAPH and PNPM_TO_YARN_HELPER name them
(the nix check sets them).

Written as unittest.TestCase, so it runs under pytest and under the stdlib
alone (python -I tests/test_pnpm_to_yarn.py).
"""

from __future__ import annotations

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

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "python"))
FIXTURES = ROOT / "tests" / "fixtures" / "pnpm-to-yarn"

import pnpm_to_yarn as p

TINY = FIXTURES / "tiny"
TINY_PJ = json.loads((TINY / "package.json").read_text(encoding="utf-8"))
TINY_LOCK = (TINY / "pnpm-lock.yaml").read_text(encoding="utf-8")
TINY_YARN = (TINY / "yarn.lock").read_text(encoding="utf-8")
TINY_PAIRS = {
    ("is-number", "7.0.0"),
    ("js-tokens", "4.0.0"),
    ("loose-envify", "1.4.0"),
    ("react", "18.3.1"),
    ("react-dom", "18.3.1"),
    ("scheduler", "0.23.2"),
    ("semver", "7.6.3"),
}

# A pnpm lock with a transitive npm alias (@isaacs/cliui's string-width-cjs is
# string-width@4.2.3), made by pnpm 9.15.9, and its conversion.
ALIAS = FIXTURES / "alias"
ALIAS_YARN = (ALIAS / "yarn.lock").read_text(encoding="utf-8")

# One more snapshot in the tiny lock's snapshots section: react-dom's variant
# whose react peer is 17.0.2, where the tiny lock's own variant has 18.3.1.
REACT_DOM_AT_17 = (
    "  react-dom@18.3.1(react@17.0.2):\n"
    "    dependencies:\n"
    "      loose-envify: 1.4.0\n"
    "      react: 17.0.2\n"
    "      scheduler: 0.23.2\n\n"
)


def with_snapshot(snapshot: str) -> str:
    """The tiny lock with snapshot put first in its snapshots section."""
    head, marker, rest = TINY_LOCK.partition("snapshots:\n\n")
    assert marker, "the tiny lock has a snapshots section"
    return head + marker + snapshot + rest


# What lockgraph writes for the tiny lock before cleanup: the root entry it
# adds, first after the header, as the fixture's yarn.lock has it without that.
ROOT_BLOCK = (
    '".@0.0.0":\n'
    '  version "0.0.0"\n'
    "  dependencies:\n"
    '    is-number "7.0.0"\n'
    '    react "18.3.1"\n'
    '    react-dom "18.3.1"\n'
    '    semver "7.6.3"\n'
    "\n"
)


def raw_yarn() -> str:
    """lockgraph's text for the tiny lock: the fixture's yarn.lock, its marker
    taken out, and the root entry put in after the header."""
    body = "\n".join(
        line for line in TINY_YARN.split("\n") if not line.startswith("# derived-from")
    )
    head, rest = body.split("\n\n\n", 1)
    return f"{head}\n\n\n{ROOT_BLOCK}{rest}"


STUB_SH = "#!/bin/sh\n"


def writable_copy(dest: Path, source: Path = TINY) -> Path:
    """A writable copy of a fixture (the tiny one by default): the store's files
    are read-only."""
    shutil.copytree(source, dest)
    for path in [dest, *dest.rglob("*")]:
        path.chmod(path.stat().st_mode | stat.S_IWUSR)
    return dest


def executable(path: Path, body: str) -> Path:
    path.write_text(STUB_SH + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


class Peers(unittest.TestCase):
    def test_a_plain_spec_is_unchanged(self) -> None:
        self.assertEqual(p.strip_peers("1.121.0"), "1.121.0")

    def test_one_suffix_is_removed(self) -> None:
        self.assertEqual(p.strip_peers("1.121.0(sass@1.108.2)"), "1.121.0")

    def test_nested_suffixes_are_removed(self) -> None:
        self.assertEqual(
            p.strip_peers("3.31.4(@tiptap/core@3.31.4(@tiptap/pm@3.31.4))"), "3.31.4"
        )

    def test_several_suffixes_are_removed(self) -> None:
        self.assertEqual(p.strip_peers("1.0.0(a@1)(b@2)"), "1.0.0")

    def test_unbalanced_parentheses_are_left_for_the_gate(self) -> None:
        self.assertEqual(p.strip_peers("1.0.0(a@1"), "1.0.0(a@1")
        self.assertEqual(p.strip_peers(")"), ")")

    def test_yarn_quote_reproduces_yarns_quoting(self) -> None:
        self.assertEqual(p.yarn_quote("stylelint@18.2.0"), "stylelint@18.2.0")
        self.assertEqual(p.yarn_quote("@types/react@19.3.3"), '"@types/react@19.3.3"')
        self.assertEqual(p.yarn_quote("1.121.0"), '"1.121.0"')
        self.assertEqual(p.yarn_quote("^10.86.0"), '"^10.86.0"')
        self.assertEqual(p.yarn_quote("true"), '"true"')


class PnpmPairs(unittest.TestCase):
    def test_the_tiny_lock_has_its_seven_packages(self) -> None:
        self.assertEqual(p.pnpm_pairs(TINY_LOCK), TINY_PAIRS)

    def test_quoted_scoped_and_peer_suffixed_keys(self) -> None:
        lock = (
            "lockfileVersion: '9.0'\n\npackages:\n\n"
            "  '@carbon/styles@1.121.0':\n    resolution: {integrity: x}\n\n"
            '  "@lit/react@1.0.8":\n    resolution: {integrity: y}\n\n'
            "  foo@2.0.0(bar@1.0.0):\n    resolution: {integrity: z}\n\n"
            "snapshots:\n\n  foo@2.0.0: {}\n"
        )
        self.assertEqual(
            p.pnpm_pairs(lock),
            {("@carbon/styles", "1.121.0"), ("@lit/react", "1.0.8"), ("foo", "2.0.0")},
        )

    def test_an_explicit_key_is_refused_by_both_readers(self) -> None:
        """pnpm writes `? key` / `: value` for a long key; one key per line is
        all these readers take, so they refuse it rather than misread it."""
        packages = (
            "lockfileVersion: '9.0'\n\npackages:\n\n"
            "  ? 'x@1.0.0(y@1)'\n  : resolution: {integrity: z}\n"
        )
        snapshots = (
            "lockfileVersion: '9.0'\n\nsnapshots:\n\n"
            "  ? 'x@1.0.0(y@1)'\n  : dependencies:\n      z: 1.0.0\n"
        )
        with self.assertRaises(ValueError):
            p.pnpm_pairs(packages)
        with self.assertRaises(ValueError):
            p.snapshot_edges(snapshots)

    def test_other_lockfile_versions_are_refused(self) -> None:
        with self.assertRaises(ValueError) as cm:
            p.pnpm_pairs("lockfileVersion: '6.0'\n\npackages:\n")
        self.assertIn("lockfileVersion '6.0'", str(cm.exception))

    def test_the_last_document_is_read(self) -> None:
        lock = (
            "---\nlockfileVersion: '9.0'\n\npackages:\n\n  env-pm@12.0.0:\n    x: 1\n"
            "---\nlockfileVersion: '9.0'\n\npackages:\n\n  is-number@7.0.0:\n    x: 1\n"
        )
        self.assertEqual(p.pnpm_pairs(lock), {("is-number", "7.0.0")})


class Cleanup(unittest.TestCase):
    def test_the_root_entry_is_removed_and_the_rest_is_unchanged(self) -> None:
        unmarked = "\n".join(
            line
            for line in TINY_YARN.split("\n")
            if not line.startswith("# derived-from")
        )
        self.assertEqual(p.cleanup(raw_yarn()), unmarked)

    def test_a_text_without_peers_or_root_is_returned_as_it_was(self) -> None:
        self.assertEqual(p.cleanup(TINY_YARN), TINY_YARN)

    def test_peer_suffixes_are_stripped_from_values(self) -> None:
        raw = (
            '"@carbon/styles@1.121.0", "@carbon/styles@1.121.0(sass@1.108.2)":\n'
            '  version "1.121.0"\n'
            "  dependencies:\n"
            '    "@carbon/icons" "11.93.0"\n'
            '    "@tiptap/core" "3.31.4(@tiptap/pm@3.31.4)"\n'
        )
        self.assertEqual(
            p.cleanup(raw),
            '"@carbon/styles@1.121.0":\n'
            '  version "1.121.0"\n'
            "  dependencies:\n"
            '    "@carbon/icons" "11.93.0"\n'
            '    "@tiptap/core" "3.31.4"\n',
        )

    def test_a_header_pattern_that_stripping_repeats_is_dropped_once(self) -> None:
        raw = 'foo@1.0.0, foo@1.0.0(x@1):\n  version "1.0.0"\n'
        self.assertEqual(p.cleanup(raw), 'foo@1.0.0:\n  version "1.0.0"\n')

    def test_a_transitive_npm_alias_is_written_as_yarn_writes_it(self) -> None:
        """lockgraph's text for @isaacs/cliui@8.0.2 as it writes it, its aliases
        in the form pnpm gives them (name@target@version, no npm:)."""
        raw = (
            '"@isaacs/cliui@8.0.2":\n'
            '  version "8.0.2"\n'
            "  dependencies:\n"
            '    string-width "5.1.2"\n'
            "    string-width-cjs string-width@4.2.3\n"
            "    strip-ansi-cjs strip-ansi@6.0.1\n"
            "\n"
            "string-width-cjs@string-width@4.2.3:\n"
            '  version "4.2.3"\n'
            "  dependencies:\n"
            '    emoji-regex "8.0.0"\n'
            "\n"
            "strip-ansi-cjs@strip-ansi@6.0.1:\n"
            '  version "6.0.1"\n'
        )
        self.assertEqual(
            p.cleanup(raw),
            '"@isaacs/cliui@8.0.2":\n'
            '  version "8.0.2"\n'
            "  dependencies:\n"
            '    string-width "5.1.2"\n'
            '    string-width-cjs "npm:string-width@4.2.3"\n'
            '    strip-ansi-cjs "npm:strip-ansi@6.0.1"\n'
            "\n"
            '"string-width-cjs@npm:string-width@4.2.3":\n'
            '  version "4.2.3"\n'
            "  dependencies:\n"
            '    emoji-regex "8.0.0"\n'
            "\n"
            '"strip-ansi-cjs@npm:strip-ansi@6.0.1":\n'
            '  version "6.0.1"\n',
        )

    def test_a_scoped_alias_target_keeps_its_scope(self) -> None:
        raw = (
            "foo@@scope/bar@1.0.0:\n"
            '  version "1.0.0"\n'
            "  dependencies:\n"
            '    foo-cjs "@scope/bar@1.0.0"\n'
        )
        self.assertEqual(
            p.cleanup(raw),
            '"foo@npm:@scope/bar@1.0.0":\n'
            '  version "1.0.0"\n'
            "  dependencies:\n"
            '    foo-cjs "npm:@scope/bar@1.0.0"\n',
        )

    def test_a_dependency_value_outside_a_dependency_block_is_left_alone(self) -> None:
        raw = (
            'foo@1.0.0:\n  version "1.0.0"\n'
            '  resolved "https://example.test/x@1.0.0.tgz"\n'
            "  optionalDependencies:\n"
            '    bar "2.0.0"\n'
        )
        self.assertEqual(p.cleanup(raw), raw)


class ParseYarn(unittest.TestCase):
    def test_the_tiny_lock_has_an_entry_per_package(self) -> None:
        entries = p.parse_yarn(TINY_YARN)
        self.assertEqual({(e.name, e.version) for e in entries}, TINY_PAIRS)

    def test_dependencies_are_read_by_name_and_spec(self) -> None:
        by_name = {e.name: e for e in p.parse_yarn(TINY_YARN)}
        self.assertEqual(
            by_name["react-dom"].deps,
            {"loose-envify": "1.4.0", "react": "18.3.1", "scheduler": "0.23.2"},
        )
        self.assertEqual(by_name["is-number"].deps, {})

    def test_optional_dependencies_are_read_too(self) -> None:
        text = (
            "# yarn lockfile v1\n\n\n"
            'host@1.0.0:\n  version "1.0.0"\n  optionalDependencies:\n'
            '    "@rollup/rollup-linux-x64-gnu" "4.9.0"\n'
            '  dependencies:\n    bar "2.0.0"\n'
        )
        (entry,) = p.parse_yarn(text)
        self.assertEqual(
            entry.deps,
            {"@rollup/rollup-linux-x64-gnu": "4.9.0", "bar": "2.0.0"},
        )

    def test_quoted_and_comma_separated_patterns(self) -> None:
        text = (
            '"@scope/a@1.0.0", "@scope/a@^1.0.0":\n  version "1.0.0"\n\n'
            'stylelint@18.2.0, stylelint@^18.2.0:\n  version "18.2.0"\n'
        )
        first, second = p.parse_yarn(text)
        self.assertEqual(first.patterns, ("@scope/a@1.0.0", "@scope/a@^1.0.0"))
        self.assertEqual(first.name, "@scope/a")
        self.assertEqual(second.patterns, ("stylelint@18.2.0", "stylelint@^18.2.0"))

    def test_an_npm_alias_is_the_package_it_installs(self) -> None:
        self.assertEqual(p.package_of("foo@npm:@scope/bar@^1.0.0"), "@scope/bar")
        self.assertEqual(p.package_of("foo@npm:bar@^1.0.0"), "bar")
        self.assertEqual(p.split_pattern("@scope/a@^1"), ("@scope/a", "^1"))
        self.assertEqual(
            p.package_of("string-width-cjs@npm:string-width@4.2.3"), "string-width"
        )


class NpmAliases(unittest.TestCase):
    def test_a_transitive_alias_spec_is_its_target_and_version(self) -> None:
        self.assertEqual(p.npm_alias("string-width@4.2.3"), "string-width@4.2.3")
        self.assertEqual(p.npm_alias("@scope/bar@1.0.0"), "@scope/bar@1.0.0")

    def test_anything_else_is_not_an_alias(self) -> None:
        for spec in (
            "5.1.2",
            "^1.0.0",
            "bar@latest",
            "bar@^1.0.0",
            "npm:bar@1.0.0",
            "@scope/bar",
            "git+ssh://git@github.com/x/y.git#abc",
        ):
            with self.subTest(spec=spec):
                self.assertIsNone(p.npm_alias(spec))


class PeerVariants(unittest.TestCase):
    """A package whose peer variants depend on different things is refused: a
    yarn 1 entry keeps one set of dependencies, so one variant's would be lost."""

    def test_the_tiny_lock_has_one_variant_per_package(self) -> None:
        self.assertEqual(p.peer_variant_problems(TINY_LOCK), [])

    def test_variants_with_different_dependencies_are_listed(self) -> None:
        (problem,) = p.peer_variant_problems(with_snapshot(REACT_DOM_AT_17))
        self.assertIn("react-dom@18.3.1 has 2 peer variants", problem)

    def test_variants_with_the_same_dependencies_are_one(self) -> None:
        # The peer suffix of a dependency is stripped before the sets are compared.
        same = (
            "  react-dom@18.3.1(x@1.0.0):\n"
            "    dependencies:\n"
            "      loose-envify: 1.4.0\n"
            "      react: 18.3.1(loose-envify@1.4.0)\n"
            "      scheduler: 0.23.2\n\n"
        )
        self.assertEqual(p.peer_variant_problems(with_snapshot(same)), [])

    def test_snapshot_edges_read_empty_snapshots_and_aliases(self) -> None:
        lock = (
            "lockfileVersion: '9.0'\n\nsnapshots:\n\n"
            "  foo@2.0.0: {}\n\n"
            "  foo@2.0.0(bar@1.0.0):\n"
            "    dependencies:\n"
            "      string-width-cjs: string-width@4.2.3(x@1)\n"
            "      '@scope/x': 1.0.0\n"
            "    optionalDependencies:\n"
            "      fsevents: 2.3.3\n"
            "    transitivePeerDependencies:\n"
            "      - x\n"
        )
        self.assertEqual(
            p.snapshot_edges(lock),
            [
                (("foo", "2.0.0"), frozenset()),
                (
                    ("foo", "2.0.0"),
                    frozenset(
                        {
                            ("string-width-cjs", "string-width@4.2.3"),
                            ("@scope/x", "1.0.0"),
                            ("fsevents", "2.3.3"),
                        }
                    ),
                ),
            ],
        )


class Gate(unittest.TestCase):
    def test_the_fixture_passes(self) -> None:
        self.assertEqual(p.gate(p.pnpm_pairs(TINY_LOCK), TINY_YARN, TINY_PJ), [])

    def test_missing_and_extra_pairs_are_listed(self) -> None:
        without = "\n\n".join(
            block
            for block in TINY_YARN.split("\n\n")
            if not block.startswith("scheduler@")
        )
        extra = TINY_YARN + '\nleft-pad@1.3.0:\n  version "1.3.0"\n'
        problems = p.gate(TINY_PAIRS, without, TINY_PJ)
        self.assertIn("missing from yarn.lock: scheduler@0.23.2", problems)
        problems = p.gate(TINY_PAIRS, extra, TINY_PJ)
        self.assertIn("extra in yarn.lock: left-pad@1.3.0", problems)

    def test_a_dependency_without_its_entry_is_listed(self) -> None:
        text = TINY_YARN.replace("js-tokens@4.0.0:", "js-tokens-renamed@4.0.0:")
        problems = p.gate(TINY_PAIRS, text, TINY_PJ)
        self.assertIn(
            "loose-envify@1.4.0 needs js-tokens@4.0.0, which yarn.lock has no entry for",
            problems,
        )

    def test_a_root_dependency_without_its_entry_is_listed(self) -> None:
        pj = {
            **TINY_PJ,
            "dependencies": {**TINY_PJ["dependencies"], "left-pad": "1.3.0"},
        }
        problems = p.gate(TINY_PAIRS, TINY_YARN, pj)
        self.assertEqual(
            problems,
            ["package.json dependencies left-pad@1.3.0 has no entry in yarn.lock"],
        )

    def test_a_peer_suffix_left_in_the_text_is_listed(self) -> None:
        text = TINY_YARN.replace('"4.0.0"', '"4.0.0(x@1.0.0)"', 1)
        problems = p.gate(TINY_PAIRS, text, TINY_PJ)
        self.assertTrue(any("still carries a peer suffix" in s for s in problems))

    def test_a_pattern_naming_two_entries_is_listed(self) -> None:
        text = TINY_YARN + '\nis-number@7.0.0:\n  version "7.0.0"\n'
        problems = p.gate(TINY_PAIRS, text, TINY_PJ)
        self.assertIn("is-number@7.0.0 names two entries in yarn.lock", problems)

    def test_a_pattern_repeated_in_one_entry_is_not_a_second_entry(self) -> None:
        text = '"is-number@7.0.0", "is-number@7.0.0":\n  version "7.0.0"\n'
        problems = p.gate({("is-number", "7.0.0")}, text, {})
        self.assertEqual(problems, [])

    def test_the_root_entry_left_in_is_an_extra_pair(self) -> None:
        problems = p.gate(TINY_PAIRS, raw_yarn(), TINY_PJ)
        self.assertTrue(any(s.startswith("extra in yarn.lock: ") for s in problems))


class Marker(unittest.TestCase):
    def test_the_marker_round_trips(self) -> None:
        sha = "ab" * 32
        text = p.insert_marker(p.cleanup(raw_yarn()), sha)
        self.assertEqual(p.marker_sha(text), sha)
        self.assertEqual(
            p.marker_sha(TINY_YARN),
            "5af627f7076dea53114e215b81785840646f5a1cd68e17ecc2e10b7059a0f248",
        )

    def test_the_marker_follows_the_yarn_header(self) -> None:
        text = p.insert_marker(
            "# THIS IS AUTOGENERATED\n# yarn lockfile v1\n\nfoo@1.0.0:\n", "0" * 64
        )
        self.assertEqual(
            text.split("\n")[:4],
            [
                "# THIS IS AUTOGENERATED",
                "# yarn lockfile v1",
                p.marker_line("0" * 64),
                "",
            ],
        )

    def test_a_text_without_a_whole_line_marker_has_none(self) -> None:
        self.assertIsNone(p.marker_sha("# yarn lockfile v1\n"))
        self.assertIsNone(p.marker_sha(p.marker_line("0" * 63) + "\n"))
        self.assertIsNone(p.marker_sha(p.marker_line("0" * 64) + " trailing\n"))

    def test_a_lockgraph_text_without_the_header_is_an_error(self) -> None:
        with self.assertRaises(p.ConvertError):
            p.insert_marker("no header\n", "0" * 64)


class Stubbed(unittest.TestCase):
    """Conversion and check run with a stub node (prints raw_yarn()) and a stub
    yarn: no network, no node, no lockgraph."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.stubs = self.tmp / "stubs"
        self.stubs.mkdir()
        raw = self.stubs / "raw.lock"
        raw.write_text(raw_yarn(), encoding="utf-8")
        node = executable(self.stubs / "node", f"cat {raw}\n")
        yarn = executable(self.stubs / "yarn", "exit 0\n")
        self.env = {
            "PNPM_TO_YARN_NODE": str(node),
            "PNPM_TO_YARN_HELPER": str(self.stubs / "helper.mjs"),
            "PNPM_TO_YARN_LOCKGRAPH": str(self.stubs / "index.js"),
            "PNPM_TO_YARN_YARN": str(yarn),
        }
        self.app = writable_copy(self.tmp / "app")
        (self.app / "yarn.lock").unlink()  # each test writes or plants its own

    def run_cli(self, *argv: str, env: dict[str, str] | None = None) -> tuple[int, str]:
        err = io.StringIO()
        with (
            unittest.mock.patch.dict(os.environ, env or self.env),
            contextlib.redirect_stderr(err),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                code = p.main(list(argv))
            except SystemExit as exc:
                code = int(exc.code or 0)
        return code, err.getvalue()

    def test_convert_writes_the_conversion_and_check_passes(self) -> None:
        self.assertEqual(self.run_cli("convert", str(self.app))[0], 0)
        self.assertEqual(
            (self.app / "yarn.lock").read_text(encoding="utf-8"), TINY_YARN
        )
        self.assertEqual(self.run_cli("check", str(self.app))[0], 0)

    def test_check_fails_when_the_yarn_lock_is_missing(self) -> None:
        code, err = self.run_cli("check", str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("yarn.lock is missing; run pnpm-to-yarn convert", err)

    def test_check_fails_on_a_stale_marker_without_running_node(self) -> None:
        self.env["PNPM_TO_YARN_NODE"] = str(self.tmp / "no-such-node")
        (self.app / "yarn.lock").write_text(
            p.marker_line("0" * 64) + "\n" + TINY_YARN, encoding="utf-8"
        )
        code, err = self.run_cli("check", str(self.app), env=self.env)
        self.assertEqual(code, 1)
        self.assertIn("yarn.lock is stale; run pnpm-to-yarn convert", err)

    def test_check_fails_on_a_yarn_lock_with_no_marker(self) -> None:
        unmarked = "\n".join(
            line
            for line in TINY_YARN.split("\n")
            if not line.startswith("# derived-from")
        )
        (self.app / "yarn.lock").write_text(unmarked, encoding="utf-8")
        code, err = self.run_cli("check", str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("has no derived-from marker", err)

    def test_check_fails_when_the_bytes_differ_from_the_conversion(self) -> None:
        self.run_cli("convert", str(self.app))
        (self.app / "yarn.lock").write_text(TINY_YARN + "\n", encoding="utf-8")
        code, err = self.run_cli("check", str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("is not the conversion of pnpm-lock.yaml", err)

    def test_a_failed_gate_fails_the_convert_with_every_problem(self) -> None:
        raw = raw_yarn().replace("js-tokens@4.0.0:", "renamed@4.0.0:")
        (self.stubs / "raw.lock").write_text(raw, encoding="utf-8")
        code, err = self.run_cli("convert", str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("missing from yarn.lock: js-tokens@4.0.0", err)
        self.assertIn("needs js-tokens@4.0.0", err)
        self.assertFalse((self.app / "yarn.lock").exists())

    def test_a_failing_lockgraph_is_a_failure_with_its_error(self) -> None:
        node = executable(
            self.stubs / "node-fail", "echo 'IRREDUCIBLE_LOSS' >&2\nexit 1\n"
        )
        self.env["PNPM_TO_YARN_NODE"] = str(node)
        code, err = self.run_cli("convert", str(self.app), env=self.env)
        self.assertEqual(code, 1)
        self.assertIn("lockgraph failed (exit 1)", err)
        self.assertIn("IRREDUCIBLE_LOSS", err)

    def test_verify_install_runs_yarns_frozen_install(self) -> None:
        self.run_cli("convert", str(self.app))
        code, err = self.run_cli("check", str(self.app), "--verify-install")
        self.assertEqual(code, 0)
        bad = executable(
            self.stubs / "yarn-bad", "echo 'lockfile needs an update' >&2\nexit 1\n"
        )
        self.env["PNPM_TO_YARN_YARN"] = str(bad)
        code, err = self.run_cli(
            "check", str(self.app), "--verify-install", env=self.env
        )
        self.assertEqual(code, 1)
        self.assertIn("yarn install --frozen-lockfile failed (exit 1)", err)

    def test_verify_install_only_runs_once_the_check_passes(self) -> None:
        bad = executable(self.stubs / "yarn-bad", "echo 'should not run' >&2\nexit 1\n")
        self.env["PNPM_TO_YARN_YARN"] = str(bad)
        code, err = self.run_cli(
            "check", str(self.app), "--verify-install", env=self.env
        )
        self.assertEqual(code, 1)
        self.assertNotIn("should not run", err)

    def test_convert_refuses_peer_variants_that_depend_on_different_things(
        self,
    ) -> None:
        (self.app / "pnpm-lock.yaml").write_text(
            with_snapshot(REACT_DOM_AT_17), encoding="utf-8"
        )
        code, err = self.run_cli("convert", str(self.app))
        self.assertEqual(code, 1)
        self.assertIn("react-dom@18.3.1 has 2 peer variants", err)
        self.assertFalse((self.app / "yarn.lock").exists())


class Refusals(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)

    def test_a_folder_needs_package_json_and_pnpm_lock(self) -> None:
        only_lock = self.tmp / "only-lock"
        only_lock.mkdir()
        (only_lock / "pnpm-lock.yaml").write_text(TINY_LOCK, encoding="utf-8")
        with self.assertRaises(p.Refusal):
            p.convert_dir(only_lock)
        with self.assertRaises(p.Refusal):
            p.check_dir(only_lock)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(["convert", str(only_lock)]), 2)
            self.assertEqual(p.main(["check", str(only_lock)]), 2)

    def test_a_lockfile_version_other_than_9_is_refused(self) -> None:
        app = writable_copy(self.tmp / "app")
        (app / "pnpm-lock.yaml").write_text(
            TINY_LOCK.replace("'9.0'", "'6.0'", 1), encoding="utf-8"
        )
        with (
            self.assertRaises(p.Refusal) as cm,
            contextlib.redirect_stderr(io.StringIO()),
        ):
            p.convert_dir(app)
        self.assertIn("lockfileVersion '6.0'", str(cm.exception))

    def test_the_tools_must_be_configured(self) -> None:
        app = writable_copy(self.tmp / "app")
        env = {k: v for k, v in os.environ.items() if not k.startswith("PNPM_TO_YARN")}
        with (
            unittest.mock.patch.dict(os.environ, env, clear=True),
            self.assertRaises(p.Refusal) as cm,
        ):
            p.convert_dir(app)
        self.assertIn("PNPM_TO_YARN_HELPER", str(cm.exception))

    def test_usage_errors_exit_2(self) -> None:
        with (
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as cm,
        ):
            p.main(["sync", "x"])
        self.assertEqual(cm.exception.code, 2)

    def test_only_a_pnpm_packageManager_is_declared(self) -> None:
        cases = {
            "pnpm@9.15.0": True,
            "pnpm@9.15.0+sha512.abc": True,
            "pnpm": True,
            "yarn@1.22.22": False,
            "pnpmx@1.0.0": False,
            "npm@10.0.0": False,
        }
        for value, expected in cases.items():
            with self.subTest(packageManager=value):
                self.assertIs(p.declares_pnpm({"packageManager": value}), expected)
        self.assertFalse(
            p.declares_pnpm({"devEngines": {"packageManager": {"name": "pnpm"}}})
        )
        self.assertFalse(p.declares_pnpm({"packageManager": 9}))

    def test_a_packageManager_naming_pnpm_is_refused_by_convert_and_check(self) -> None:
        app = writable_copy(self.tmp / "app")
        (app / "yarn.lock").unlink()
        pj = json.loads((app / "package.json").read_text(encoding="utf-8"))
        pj["packageManager"] = "pnpm@9.15.0"
        (app / "package.json").write_text(json.dumps(pj), encoding="utf-8")
        with self.assertRaises(p.Refusal) as cm:
            p.convert_dir(app)
        self.assertIn("packageManager", str(cm.exception))
        with self.assertRaises(p.Refusal):
            p.check_dir(app)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(p.main(["convert", str(app)]), 2)
            self.assertEqual(p.main(["check", str(app)]), 2)
        self.assertFalse((app / "yarn.lock").exists())


@unittest.skipUnless(
    os.environ.get("PNPM_TO_YARN_LOCKGRAPH") and os.environ.get("PNPM_TO_YARN_HELPER"),
    "needs the pinned lockgraph and its helper (the nix check sets them)",
)
class Pinned(unittest.TestCase):
    """The real conversion of the tiny fixture: lockgraph's text, cleaned and
    gated, is the committed yarn.lock byte for byte, and check passes on it."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.app = writable_copy(self.tmp / "tiny")

    def test_convert_reproduces_the_committed_yarn_lock(self) -> None:
        self.assertEqual(p.convert_dir(self.app), TINY_YARN)

    def test_check_passes_on_the_committed_yarn_lock(self) -> None:
        (self.app / "yarn.lock").write_text(TINY_YARN, encoding="utf-8")
        self.assertEqual(p.check_dir(self.app), [])

    def test_a_transitive_npm_alias_converts_to_its_committed_yarn_lock(self) -> None:
        """pnpm 9's transitive npm alias, which lockgraph writes without yarn's
        `npm:`: the conversion is the committed yarn.lock byte for byte."""
        app = writable_copy(self.tmp / "alias", ALIAS)
        (app / "yarn.lock").unlink()
        self.assertEqual(p.convert_dir(app), ALIAS_YARN)
        (app / "yarn.lock").write_text(ALIAS_YARN, encoding="utf-8")
        self.assertEqual(p.check_dir(app), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
