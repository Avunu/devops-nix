"""One rolling channel (DESIGN §16.D): the deprecation table, named snapshots and
per-major profile branches."""

import contextlib
import dataclasses
import datetime
import io
import tempfile
import unittest
from pathlib import Path

from support import STUB, product_copy, run_cli, without_fixtures

from standards_core.common import config
from standards_core.common.report import ConfigError
from standards_core.product import Removed, Renamed
from standards_core.testing import conformance

RENAMED = (
    Renamed("python-lint.max-line", "python-lint.line-length", "2026-12-01"),
    Renamed("hygiene.line-length", "editorconfig.line-length", "2026-12-01"),
)
REMOVED = (
    Removed("python-lint.legacy", "renamed to python-lint.select on 2026-06-01"),
)


def with_table(product=STUB, renamed=RENAMED, removed=REMOVED, **modules):
    return dataclasses.replace(
        product,
        modules=dataclasses.replace(
            product.modules, renamed=renamed, removed=removed, **modules
        ),
    )


DEPRECATING = with_table()


def app(**table):
    return {
        "project": {"name": "demo_unit"},
        "tool": {"stub-nix": {"schema": 1, "major": 1, **table}},
    }


def resolve(product, doc, **kwargs):
    """``resolve_doc``, and what it printed on stderr."""
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        resolved = config.resolve_doc(product, doc, on_github=True, **kwargs)
    return resolved, err.getvalue()


class WarnedCase(unittest.TestCase):
    def setUp(self):
        config._WARNED.clear()
        self.addCleanup(config._WARNED.clear)


class TestTheTable(unittest.TestCase):
    def build(self, **modules):
        with self.assertRaises(ValueError) as caught:
            with_table(**modules)
        return str(caught.exception)

    def test_a_good_table_builds(self):
        self.assertEqual(DEPRECATING.modules.deprecation_days, 90)
        self.assertEqual(config.renamed(DEPRECATING), RENAMED)
        self.assertEqual(config.removed(DEPRECATING), REMOVED)

    def test_bad_tables_are_product_bugs(self):
        cases = {
            "is not a dotted key path": {
                "renamed": (Renamed("a..b", "c", "2026-01-01"),)
            },
            "renamed to itself": {"renamed": (Renamed("a", "a", "2026-01-01"),)},
            "listed twice": {
                "renamed": (
                    Renamed("a", "b", "2026-01-01"),
                    Renamed("a", "c", "2026-01-01"),
                )
            },
            "is not YYYY-MM-DD": {"renamed": (Renamed("a", "b", "December"),)},
            "is renamed too": {
                "renamed": (
                    Renamed("a", "b", "2026-01-01"),
                    Renamed("b", "c", "2026-01-01"),
                )
            },
            "also in modules.renamed": {
                "renamed": (Renamed("a", "b", "2026-01-01"),),
                "removed": (Removed("a", "gone"),),
            },
            "the message is empty": {"removed": (Removed("a", " "),)},
            "deprecation_days must be positive": {"deprecation_days": 0},
        }
        for text, modules in cases.items():
            with self.subTest(text):
                modules = {"renamed": (), "removed": (), **modules}
                self.assertIn(text, self.build(**modules))


class TestMigrate(WarnedCase):
    def test_a_renamed_key_moves(self):
        doc = {"python-lint": {"max-line": 100, "enable": True}}
        out, warnings = config.migrate(DEPRECATING, doc, "pyproject.toml")
        self.assertEqual(out, {"python-lint": {"line-length": 100, "enable": True}})
        self.assertEqual(doc, {"python-lint": {"max-line": 100, "enable": True}})
        self.assertEqual(
            warnings,
            [
                (
                    "pyproject.toml: python-lint.max-line is renamed to"
                    " python-lint.line-length (since 2026-12-01): set python-lint.line-length"
                    " instead; the old name may be refused after 2027-03-01"
                )
            ],
        )

    def test_a_table_the_move_empties_goes(self):
        out, _ = config.migrate(DEPRECATING, {"hygiene": {"line-length": 3}}, "x")
        self.assertEqual(out, {"editorconfig": {"line-length": 3}})

    def test_both_names_and_a_removed_key_are_exit_2(self):
        doc = {"python-lint": {"max-line": 1, "line-length": 2, "legacy": True}}
        with self.assertRaises(ConfigError) as caught:
            config.migrate(DEPRECATING, doc, "pyproject.toml [tool.stub-nix]")
        self.assertEqual(caught.exception.code, 2)
        message = str(caught.exception)
        self.assertIn(
            "pyproject.toml [tool.stub-nix]: python-lint.legacy was removed: renamed"
            " to python-lint.select on 2026-06-01",
            message,
        )
        self.assertIn(
            "python-lint.max-line and python-lint.line-length are both set", message
        )

    def test_not_strict_reads_an_old_snapshot(self):
        doc = {"python-lint": {"max-line": 1, "line-length": 2, "legacy": True}}
        out, _ = config.migrate(DEPRECATING, doc, "x", strict=False)
        self.assertEqual(out, {"python-lint": {"line-length": 2}})

    def test_a_scalar_in_the_way_is_exit_2(self):
        with self.assertRaisesRegex(ConfigError, "editorconfig is not a table"):
            config.migrate(
                DEPRECATING, {"hygiene": {"line-length": 3}, "editorconfig": 1}, "x"
            )


class TestResolution(WarnedCase):
    def test_the_checkout_table_before_its_schema(self):
        doc = app(profile="recommended", **{"python-lint": {"max-line": 100}})
        # Without the table the old key is unknown to the schema.
        with self.assertRaisesRegex(ConfigError, "max-line"):
            config.resolve_doc(STUB, doc, on_github=True)
        r, err = resolve(DEPRECATING, doc, where="sub/pyproject.toml")
        self.assertEqual(r.cfg["python-lint"]["line-length"], 100)
        self.assertEqual(r.source("python-lint.line-length"), "app")
        self.assertEqual(len(r.warnings), 1)
        self.assertEqual(
            err,
            "stub-nix: warning: sub/pyproject.toml [tool.stub-nix]: python-lint.max-line"
            " is renamed to python-lint.line-length (since 2026-12-01): set"
            " python-lint.line-length instead; the old name may be refused after"
            " 2027-03-01\n",
        )
        # Once per key and file in a process.
        r, err = resolve(DEPRECATING, doc, where="sub/pyproject.toml")
        self.assertEqual((len(r.warnings), err), (1, ""))

    def test_quiet_keeps_the_warning_unprinted(self):
        doc = app(**{"python-lint": {"max-line": 100}})
        r, err = resolve(DEPRECATING, doc, quiet=True)
        self.assertEqual((len(r.warnings), err), (1, ""))

    def test_a_removed_key_is_exit_2(self):
        doc = app(**{"python-lint": {"legacy": True}})
        with self.assertRaises(ConfigError) as caught:
            config.resolve_doc(DEPRECATING, doc, on_github=True)
        self.assertEqual(caught.exception.code, 2)
        self.assertIn("python-lint.select on 2026-06-01", str(caught.exception))

    def test_the_org_profile(self):
        profile = {
            "schema": 1,
            "name": "example-org",
            "extends": "recommended",
            "python-lint": {"max-line": 120},
        }
        doc = app(profile="./prof")
        r, err = resolve(DEPRECATING, doc, profile_doc=profile)
        self.assertEqual(r.cfg["python-lint"]["line-length"], 120)
        self.assertEqual(r.source("python-lint.line-length"), "org:./prof")
        self.assertIn("profile ./prof: python-lint.max-line is renamed", err)
        self.assertEqual(r.builtin_ref, "recommended")

    def test_profile_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.toml"
            path.write_text(
                'schema = 1\nname = "org"\nextends = "recommended"\n\n'
                "[python-lint]\nmax-line = 120\n"
            )
            product = without_fixtures(DEPRECATING)
            code, _out, err = run_cli(
                product, "profile", "validate", str(path), cwd=tmp
            )
        self.assertEqual(code, 0, err)
        self.assertIn("python-lint.max-line is renamed", err)


class TestConformance(unittest.TestCase):
    def test_the_window(self):
        product = with_table(deprecation_days=30)
        end = datetime.date(2026, 12, 31)
        self.assertEqual(config.window_end(product, RENAMED[0]), end)
        self.assertEqual(config.expired(product, end), [])
        self.assertEqual(
            config.expired(product, end + datetime.timedelta(days=1)), list(RENAMED)
        )
        problems = conformance._deprecations(product, datetime.date(2027, 6, 1))
        self.assertIn(
            "modules.renamed 'python-lint.max-line' → 'python-lint.line-length': its"
            " deprecation window (30 days from 2026-12-01) ended on 2026-12-31; move it"
            " to modules.removed, with a message naming python-lint.line-length",
            problems,
        )
        self.assertEqual(conformance._deprecations(product, end), [])

    def test_the_new_key_is_a_schema_key(self):
        product = with_table(
            renamed=(Renamed("a.b", "python-lint.nope", "2026-12-01"),)
        )
        problems = conformance._deprecations(product, datetime.date(2026, 12, 2))
        self.assertEqual(
            problems,
            [
                (
                    "modules.renamed 'a.b': its new key 'python-lint.nope' is in neither the"
                    " profile nor the app schema"
                )
            ],
        )


SNAPSHOT_1_1 = """\
schema = 1
name = "recommended"
description = "The second snapshot."

[dev-shell]
enable = true

[editorconfig]
enable = true
line-length = 100
"""


class TestNamedSnapshots(WarnedCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.product = product_copy(STUB, Path(self.tmp.name))
        profiles = self.product.data_root / "profiles"
        (profiles / "recommended@1.1.toml").write_text(SNAPSHOT_1_1)

    def test_a_named_snapshot_is_the_family_with_its_differences(self):
        r, err = resolve(self.product, app(profile="recommended@1.0"))
        plain, _ = resolve(self.product, app(profile="recommended"))
        self.assertEqual(r.profile["name"], "recommended@1.1")
        self.assertEqual(r.modules, plain.modules)
        self.assertEqual(r.cfg | {"profile": None}, plain.cfg | {"profile": None})
        lines = err.splitlines()
        self.assertEqual(
            lines[0],
            'stub-nix: warning: pyproject.toml [tool.stub-nix] profile: "recommended@1.0"'
            " names a frozen snapshot; snapshots are retired, so it resolves to"
            ' "recommended" (recommended@1.1 in stub-nix-tools 1.0.0): write'
            ' "recommended". Defaults that differ from recommended@1.0:',
        )
        self.assertIn("stub-nix: warning:   editorconfig.line-length: 88 → 100", lines)
        self.assertIn("stub-nix: warning: to keep an old value, set it:", lines)
        self.assertIn("stub-nix: warning:   editorconfig.line-length = 88", lines)
        self.assertIn('stub-nix: warning:   python-lint.tool = "ruff"', lines)

    def test_an_org_profiles_extends(self):
        profile = {"schema": 1, "name": "org", "extends": "recommended@1.0"}
        r, err = resolve(self.product, app(profile="./prof"), profile_doc=profile)
        self.assertEqual(r.profile["name"], "org")
        self.assertEqual(r.builtin, "recommended@1.1")
        self.assertIn('profile ./prof extends: "recommended@1.0" names a frozen', err)

    def test_the_newest_snapshot_by_name(self):
        r, _ = resolve(self.product, app(profile="recommended@1.1"))
        self.assertIn("No default differs.", r.warnings[0])

    def test_a_retired_snapshot_file(self):
        (self.product.data_root / "profiles" / "recommended@1.0.toml").unlink()
        config._snapshots.cache_clear()
        self.addCleanup(config._snapshots.cache_clear)
        r, _ = resolve(self.product, app(profile="recommended@1.0"))
        self.assertEqual(r.profile["name"], "recommended@1.1")
        self.assertIn("recommended@1.0 is not shipped", r.warnings[0])
        self.assertEqual(
            config.builtin_names(self.product), ["minimal", "recommended@1.1"]
        )

    def test_listed_and_rendered_are_the_families(self):
        self.assertEqual(config.listed_names(self.product), ["minimal", "recommended"])
        code, out, err = run_cli(self.product, "profile", "list", cwd=self.tmp.name)
        self.assertEqual(code, 0, err)
        self.assertEqual(
            [line.split()[0] for line in out.splitlines()], ["minimal", "recommended"]
        )

    def test_an_old_snapshot_only_has_to_load(self):
        # Data for the warnings, not a profile a checkout resolves: a key the schema
        # no longer has is fine there.
        path = self.product.data_root / "profiles" / "recommended@1.0.toml"
        path.write_text(path.read_text() + "\n[extras.gone]\nx = 1\n")
        problems = conformance.check(without_fixtures(self.product), render=False)
        self.assertEqual(problems, [])


class TestPerMajorBranches(WarnedCase):
    def test_per_major_ref(self):
        cases = {
            "github:example/profile/v2": "github:example/profile/release",
            "gitlab:example/profile/v10": "gitlab:example/profile/release",
            "git+https://example.org/profile.git?ref=v1": (
                "git+https://example.org/profile.git?ref=release"
            ),
            "git+https://example.org/p.git?dir=x&ref=refs/heads/v3": (
                "git+https://example.org/p.git?dir=x&ref=release"
            ),
            "github:example/profile/release": None,
            "github:example/profile": None,
            "github:example/profile/v2.1": None,
            "github:example/profile/vNext": None,
            "./prof": None,
            "recommended": None,
        }
        for ref, to in cases.items():
            with self.subTest(ref):
                self.assertEqual(config.per_major_ref(ref), to)

    def test_resolution_warns(self):
        profile = {"schema": 1, "name": "org", "extends": "recommended"}
        ref = "github:example/profile/v2"
        r, err = resolve(STUB, app(profile=ref), profile_doc=profile)
        self.assertEqual(
            err,
            "stub-nix: warning: pyproject.toml [tool.stub-nix] profile:"
            " 'github:example/profile/v2' follows a per-major profile branch;"
            " per-major profile branches are retired and stop moving: follow /release"
            " ('github:example/profile/release')\n",
        )
        r, err = resolve(
            STUB, app(profile=ref.replace("v2", "release")), profile_doc=profile
        )
        self.assertEqual((r.warnings, err), ([], ""))

    def test_audit_names_the_release_branch(self):
        from types import SimpleNamespace

        from standards_core.commands.repo import audit

        lock = {
            "version": 7,
            "root": "root",
            "nodes": {
                "root": {"inputs": {"standards-profile": "sp"}},
                "sp": {"locked": {"rev": "a" * 40}},
            },
        }
        a = SimpleNamespace(
            product=STUB,
            r="example/unit",
            t=SimpleNamespace(
                resolved=SimpleNamespace(profile={"source": "github:example/p/v2"})
            ),
        )
        self.assertEqual(
            audit._profile_notes(a, lock),
            [
                (
                    "standards profile on a per-major branch (github:example/p/v2):"
                    " per-major profile branches are retired and stop moving; follow"
                    " /release: github:example/p/release"
                )
            ],
        )

    def test_rollout_profile_to_warns(self):
        from unittest import mock

        from standards_core.commands.repo import targets

        with (
            mock.patch.object(targets, "entries", return_value=([], None)),
            mock.patch.object(targets, "cleanup"),
        ):
            code, _out, err = run_cli(
                STUB,
                "repo",
                "rollout",
                "--repo",
                "example/unit",
                "--profile-to",
                "github:example/p/v2",
            )
        self.assertEqual(code, 0, err)
        self.assertIn(
            "stub-nix repo rollout: warning: --profile-to: 'github:example/p/v2'"
            " follows a per-major profile branch",
            err,
        )


if __name__ == "__main__":
    unittest.main()
