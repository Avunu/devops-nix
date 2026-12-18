"""``Identity.noun`` (DESIGN §3.2): what the core's messages call one opted-in
repository. The default, "checkout", keeps every message as it was; a product that sets
"app" gets "app's" in each message that names the unit, and "checkout" in none of its
flag help.

Each case runs for the stub as it is and for ``APP``, a copy of it with ``noun = "app"``.
"""

import argparse
import dataclasses
import unittest
from pathlib import Path

from support import STUB, git, run_cli
from support.checkouts import CheckoutCase
from test_standards import BARE

from standards_core import cli
from standards_core import product as api
from standards_core.common import config, flakelock, schema
from standards_core.common.report import ConfigError, EnvError
from standards_core.scaffold import context, engine
from standards_core.scaffold.context import default_load_checkout


def with_noun(product, noun: str):
    """``product`` with ``identity.noun = noun``, loading its checkouts as itself."""
    out = dataclasses.replace(
        product,
        identity=dataclasses.replace(product.identity, noun=noun),
        hooks=dataclasses.replace(
            product.hooks, load_checkout=lambda root: default_load_checkout(out, root)
        ),
    )
    return out


APP = with_noun(STUB, "app")
# (product, the noun its messages use)
BOTH = ((STUB, "checkout"), (APP, "app"))


def message_of(fn) -> str:
    try:
        fn()
    except (ConfigError, EnvError) as e:
        return str(e)
    raise AssertionError("no ConfigError or EnvError")


class TestIdentity(unittest.TestCase):
    def test_default_is_checkout(self):
        self.assertEqual(STUB.identity.noun, "checkout")
        self.assertEqual(APP._problems(), [])

    def test_a_noun_that_is_no_slug_is_refused(self):
        for bad in ("App", "", "app's", "an app"):
            with (
                self.subTest(noun=bad),
                self.assertRaisesRegex(ValueError, "identity.noun"),
            ):
                with_noun(STUB, bad)

    def test_first_opt_in_message_formats_noun(self):
        for noun in ("checkout", "app"):
            text = api.FIRST_OPT_IN_MESSAGE.format(
                path="p", name="n", noun=noun, hint="h", diff="d"
            )
            self.assertTrue(text.startswith(f"p is the {noun}'s own and differs"))


class TestMessages(unittest.TestCase):
    """Each message that names the unit, raised directly."""

    def test_schema_app_only_key(self):
        node = {"$ref": "#/$defs/modules/extras"}
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                errors = schema.Validator(
                    product, "modules.schema.json", "p", app_only_allowed=False
                ).errors({"browser": False}, node)
                self.assertEqual(
                    errors,
                    [
                        f"p.browser: an app-only key; set it in the {noun}'s [tool.stub-nix]"
                    ],
                )

    def test_config_app_only_key_in_a_profile(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: config.validate_profile(
                        p, {"extends": "minimal", "major": 1}, "org:x", org=True
                    )
                )
                self.assertIn(
                    f"org:x.major: an app-only key; set it in the {noun}'s"
                    " [tool.stub-nix]",
                    message,
                )

    def test_config_profile_only_key_in_the_table(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: config.validate_app(p, {"extends": "minimal"})
                )
                self.assertIn(
                    f"[tool.stub-nix].extends: a profile-only key; a single {noun} that"
                    ' needs it uses an in-repo profile (profile = "./<dir>")',
                    message,
                )

    def test_config_in_repo_profile_outside(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: config.org_profile_dir(p, "./../x", Path("/r"))
                )
                self.assertEqual(
                    message,
                    f"profile './../x': an in-repo profile must stay inside the {noun}",
                )

    def test_config_required_module(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                cfg = {"dev-shell": {"enable": False}}
                message = message_of(
                    lambda p=product, c=cfg: config._modules(p, c, c, True, [])
                )
                self.assertEqual(
                    message,
                    f"module dev-shell is required: every opted-in {noun} has it"
                    " (enable = false is invalid)",
                )

    def test_config_org_profile_needs_a_directory(self):
        doc = {
            "tool": {"stub-nix": {"schema": 1, "profile": "github:o/r", "major": 16}}
        }
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: config.resolve_doc(p, doc, quiet=True)
                )
                self.assertEqual(
                    message,
                    f"profile 'github:o/r' needs the {noun}'s directory to be read",
                )

    def test_pins_unknown_input(self):
        lock = {"nodes": {"root": {"inputs": {}}}, "root": "root", "version": 7}
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: flakelock.locked_pin(p, lock, "nope")
                )
                self.assertEqual(
                    message,
                    f"flake.lock has no input 'nope', neither the {noun}'s nor stub-nix's",
                )

    def test_managed_path_outside(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(
                    lambda p=product: engine.inside(p, Path("/r"), "../x")
                )
                self.assertTrue(
                    message.startswith(f"'../x' is not a path inside the {noun}:")
                )

    def test_extra_file_outside(self):
        cfg = {
            "extra-files": [
                {
                    "path": "../x",
                    "strategy": "whole",
                    "module": "hygiene",
                    "template": "x.j2",
                }
            ]
        }
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                message = message_of(lambda p=product: engine.entries_for(p, cfg))
                self.assertEqual(
                    message, f"[[extra-files]] ../x must stay inside the {noun}"
                )

    def test_shallow_history(self):
        for noun in ("checkout", "app"):
            with self.subTest(noun=noun):
                history = context.History()
                history.truncated = True
                history.noun = noun
                message = message_of(lambda h=history: context.ever(h, lambda t: False))
                self.assertIn(f"config file since the {noun} opted in", message)


def flag_help(parser: argparse.ArgumentParser) -> list[str]:
    """Every flag's and subcommand's one-line help, through the whole command tree."""
    out: list[str] = []
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            out += [c.help or "" for c in action._choices_actions]
            for sub in action.choices.values():
                out += flag_help(sub)
        elif action.help:
            out.append(action.help)
    return out


class TestHelp(unittest.TestCase):
    def test_default_help_is_unchanged(self):
        helps = "\n".join(flag_help(cli.build_parser(STUB)))
        for text in (
            "the checkout's resolved configuration and modules",
            "(default: the checkout's)",
            "the <owner>/<repo> the checkout locks the engine from ($engine)",
            "(default: the checkout root's, beside its flake.nix)",
            "managed files of the checkout in the current directory",
        ):
            self.assertIn(text, helps)

    def test_app_help_names_no_checkout(self):
        helps = flag_help(cli.build_parser(APP))
        self.assertEqual([h for h in helps if "checkout" in h], [])
        joined = "\n".join(helps)
        for text in (
            "the app's resolved configuration and modules",
            "(default: the app's)",
            "the <owner>/<repo> the app locks the engine from ($engine)",
            "(default: the app root's, beside its flake.nix)",
            "managed files of the app in the current directory",
        ):
            self.assertIn(text, joined)

    def test_pin_path_description(self):
        for product, noun in BOTH:
            with self.subTest(noun=noun):
                code, out, _ = run_cli(product, "pin-path", "--help")
                self.assertEqual(code, 0)
                self.assertIn(f"the {noun}'s own input", " ".join(out.split()))


class SeedStays(CheckoutCase):
    """A seed whose module turns off stays, and the notice names whose it is now."""

    def test_seed_stays(self):
        noun = self.product.identity.noun
        self.synced()
        self.write(
            "pyproject.toml",
            self.read("pyproject.toml") + "\n[tool.stub-nix.hygiene]\nenable = false\n",
        )
        code, _, err = self.fn("sync", "--write")
        self.assertEqual(code, 0, err)
        self.assertIn(
            ".git-blame-ignore-revs stays: its module is off now, and the file is the"
            f" {noun}'s",
            err,
        )

    def test_shallow_clone(self):
        noun = self.product.identity.noun
        self.synced()
        self.write(
            "pyproject.toml",
            self.read("pyproject.toml")
            + "\n[tool.stub-nix.python-lint]\nenable = false\n",
        )
        self.commit()
        clone = Path(self._tmp.name) / "shallow"
        git(self.root, "clone", "-q", "--depth", "1", f"file://{self.root}", str(clone))
        code, out, err = run_cli(self.product, "sync", "--check", cwd=clone)
        self.assertEqual(code, 3, out + err)
        self.assertIn(f"since the {noun} opted in", out + err)


class AppSeedStays(SeedStays):
    product = APP


class FirstOptIn(CheckoutCase):
    """The first opt-in's refusal of an unmanaged flake.nix names whose it is."""

    def setUp(self) -> None:
        super().setUp()
        self.product = dataclasses.replace(
            self.product,
            hooks=dataclasses.replace(
                self.product.hooks,
                new_target_table=lambda root, checkout, args, profile: {"major": 16},
            ),
        )
        self.write("pyproject.toml", BARE)
        self.write(
            "flake.nix",
            '{\n  inputs.stub-nix.url = "github:example/stub-nix";\n'
            "  outputs = _: { };\n  # mine\n}\n",
        )
        self.commit()

    def test_an_own_flake_names_the_noun(self):
        noun = self.product.identity.noun
        code, out, err = self.fn("sync", "--check", "--standards", "recommended")
        self.assertEqual(code, 2, out + err)
        self.assertIn(
            f"flake.nix is the {noun}'s own and differs from what stub-nix writes",
            out + err,
        )


class AppFirstOptIn(FirstOptIn):
    product = APP
