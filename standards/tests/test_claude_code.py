"""The ``claude-code`` optional core module (DESIGN §4.2, §16.C) and the manifest's
``executable`` key: a product that opts in gets the module's fragment, template, schema,
handler and context value, and one that does not sees no change; ``.claude/settings.json``'s
hook group (merge cases, retraction, idempotency); ``.claude/hooks/prek-pre-commit.sh``
(whole, executable, exec-bit drift); the ``.gitignore`` lines a product appends; the live
condition; and the hook script itself against a fake prek: which commands it acts on,
which files and message it hands prek, and what Claude sees when prek fails."""

import atexit
import dataclasses
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

import jinja2
from support import KIT, STUB, product_copy
from support.checkouts import CheckoutCase
from test_kit import KitCase

from standards_core.common import schema
from standards_core.common.report import ConfigError
from standards_core.product import Modules
from standards_core.scaffold import claude_code, engine, handlers, manifest
from standards_core.scaffold import render as rendering
from standards_core.scaffold.globs import ManifestError
from standards_core.testing import conformance
from standards_core.testing.fakes import git

SCRIPT = claude_code.SCRIPT
SETTINGS = claude_code.SETTINGS
WANTED = claude_code.group({"claude-code": {"timeout": 600}})
# What a checkout may already have in its settings: its own hooks and settings stay its own.
OWN = {
    "permissions": {"allow": ["Bash(npm test:*)"]},
    "hooks": {
        "PreToolUse": [
            {
                "matcher": "Edit",
                "hooks": [{"type": "command", "command": "./lint-edit.sh"}],
            }
        ],
        "PostToolUse": [
            {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo done"}]}
        ],
    },
    "env": {"FOO": "1"},
}

_TMP = tempfile.TemporaryDirectory()
atexit.register(_TMP.cleanup)


def opted_in(product, name: str, *, extra: dict | None = None):
    """``product`` opting into ``claude-code``: listed in ``modules.names`` and
    ``modules.core_optional``, declared in its ``modules.schema.json``, and its
    ``.gitignore`` dev-shell block (when it has one) appending the module's lines.
    ``extra`` adds manifest fragments (file name → document)."""
    modules = dataclasses.replace(
        product.modules,
        names=(*product.modules.names, "claude-code"),
        core_optional=("claude-code",),
    )
    copy = product_copy(product, Path(_TMP.name) / name, modules=modules)
    path = Path(copy.data_root) / "schema" / "modules.schema.json"
    doc = json.loads(path.read_text())
    doc["$defs"]["module-name"]["enum"].append("claude-code")
    doc["$defs"]["modules"]["claude-code"] = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"enable": {"type": "boolean", "default": False}},
    }
    path.write_text(json.dumps(doc, indent=2) + "\n")
    block = Path(copy.data_root) / "templates" / "gitignore-dev-shell.j2"
    if block.is_file():
        block.write_text(
            block.read_text()
            + "{% if claude_code.gitignore %}\n\n{{ claude_code.gitignore }}{% endif %}"
        )
    for file, fragment in (extra or {}).items():
        (Path(copy.data_root) / "manifest.d" / file).write_text(json.dumps(fragment))
    return copy


KIT_ON = opted_in(KIT, "kit")


def rendered_script(product=KIT_ON, docs: str | None = None) -> str:
    identity = product.identity
    value = {
        "managed": rendering.header(product, "shell", False).rstrip("\n"),
        "docs": identity.docs_url if docs is None else docs,
        "cli": identity.cli,
        "env": f"{identity.env_prefix}_PREK_OUT",
    }
    template = rendering.environment(product).get_template(
        "claude-code/prek-pre-commit.sh"
    )
    return template.render(claude_code=value)


# --- opting in ---------------------------------------------------------------------------


class TestOptIn(unittest.TestCase):
    def test_a_product_that_does_not_opt_in_sees_no_change(self):
        for product in (STUB, KIT):
            with self.subTest(product=product.identity.name):
                paths = {e.path for e in manifest.load(product).entries}
                self.assertFalse({SCRIPT, SETTINGS} & paths)
                self.assertNotIn("claude-settings", handlers.registry(product))
                core = schema.load(product, "core.schema.json")["$defs"]
                self.assertNotIn("optional-modules", core)
                for name in (schema.PROFILE, schema.APP):
                    doc = schema.load(product, name)
                    self.assertNotIn("claude-code", doc["properties"])
                    self.assertNotIn("claude-code", doc["$defs"]["modules"])
                env = rendering.environment(product)
                with self.assertRaises(jinja2.TemplateNotFound):
                    env.get_template("claude-code/prek-pre-commit.sh")

    def test_a_product_of_its_own_may_ship_the_same_names(self):
        """Not opted in, a product's own claude-code.json and settings entry are just
        its own: no clash with the core's."""
        own = {
            "entries": [
                {
                    "path": SETTINGS,
                    "template": "SECURITY.md.j2",
                    "strategy": "whole",
                    "module": "hygiene",
                }
            ]
        }
        product = product_copy(STUB, Path(_TMP.name) / "own")
        (Path(product.data_root) / "manifest.d" / "claude-code.json").write_text(
            json.dumps(own)
        )
        entries = [e for e in manifest.load(product).entries if e.path == SETTINGS]
        self.assertEqual([e.fragment for e in entries], ["claude-code.json"])

    def test_an_opted_in_product_gets_the_module(self):
        entries = {e.path: e for e in manifest.load(KIT_ON).entries}
        self.assertTrue(entries[SCRIPT].executable)
        self.assertEqual(entries[SETTINGS].handler, "claude-settings")
        self.assertIsInstance(
            handlers.registry(KIT_ON)["claude-settings"],
            claude_code.ClaudeSettingsHandler,
        )
        module = schema.load(KIT_ON, schema.PROFILE)["$defs"]["modules"]["claude-code"]
        self.assertEqual(set(module["properties"]), {"enable", "timeout"})
        defaults = schema.defaults(KIT_ON, schema.PROFILE)["claude-code"]
        self.assertEqual(defaults, {"enable": False, "timeout": 600})
        self.assertEqual(conformance.check(KIT_ON, render=False), [])

    def test_product_rules(self):
        names = STUB.modules.names
        for modules, problem in (
            (
                Modules(names, core_optional=("claude-code",)),
                "modules.core_optional names 'claude-code', which modules.names lacks",
            ),
            (
                Modules((*names, "agents"), core_optional=("agents",)),
                "modules.core_optional names 'agents', not an optional core module",
            ),
            (
                Modules(
                    (*names, "claude-code"),
                    core_optional=("claude-code", "claude-code"),
                ),
                "modules.core_optional lists a module twice",
            ),
        ):
            with self.subTest(problem=problem), self.assertRaises(ValueError) as e:
                dataclasses.replace(STUB, modules=modules)
            self.assertIn(problem, str(e.exception))
        with self.assertRaises(ValueError) as e:
            dataclasses.replace(
                KIT_ON,
                handlers={"claude-settings": claude_code.ClaudeSettingsHandler()},
            )
        self.assertIn(
            "shadows the optional core module claude-code's", str(e.exception)
        )

    def test_an_opted_in_product_may_not_manage_the_modules_paths(self):
        clash = {
            "entries": [
                {
                    "path": SETTINGS,
                    "template": "envrc.j2",
                    "strategy": "whole",
                    "module": "editor",
                }
            ]
        }
        product = opted_in(KIT, "clash", extra={"agents.json": clash})
        with self.assertRaises(ManifestError) as e:
            manifest.load(product)
        self.assertIn(f"{SETTINGS} is listed in manifest.d/", str(e.exception))
        problems = conformance.check(product, render=False)
        self.assertTrue(any(SETTINGS in p for p in problems), problems)
        shadow = opted_in(KIT, "shadow", extra={"claude-code.json": {"entries": []}})
        with self.assertRaises(ManifestError) as e:
            manifest.load(shadow)
        self.assertIn("is the optional core module claude-code's", str(e.exception))

    def test_a_product_template_of_the_same_name_replaces_the_cores(self):
        """DESIGN §4.6: the product's data root comes first, for an optional module's
        template too (a product that keeps a script of its own)."""
        product = opted_in(KIT, "override")
        own = Path(product.data_root) / "templates" / "claude-code"
        own.mkdir(parents=True)
        (own / "prek-pre-commit.sh").write_text("#!/bin/sh\n{{ claude_code.cli }}\n")
        self.assertEqual(rendered_script(product), "#!/bin/sh\nkit-nix\n")

    def test_only_a_whole_file_can_be_executable(self):
        raw = {
            "path": "x.json",
            "strategy": "json-merge",
            "module": "editor",
            "executable": True,
        }
        with self.assertRaises(ManifestError) as e:
            manifest.parse(KIT, {"x.json": {"entries": [raw]}})
        self.assertIn("only a whole file can be executable", str(e.exception))


# --- the settings merge -------------------------------------------------------------------


class TestSettingsMerge(unittest.TestCase):
    def test_a_new_file_holds_only_the_hook(self):
        self.assertEqual(
            claude_code.merge(None, WANTED), {"hooks": {"PreToolUse": [WANTED]}}
        )
        self.assertEqual(
            WANTED,
            {
                "matcher": "Bash",
                "hooks": [
                    {
                        "type": "command",
                        "command": 'bash "$CLAUDE_PROJECT_DIR/.claude/hooks/'
                        'prek-pre-commit.sh"',
                        "timeout": 600,
                    }
                ],
            },
        )

    def test_the_checkouts_keys_and_hooks_stay_and_it_round_trips(self):
        merged = claude_code.merge(OWN, WANTED)
        self.assertEqual(
            merged["hooks"]["PreToolUse"], [*OWN["hooks"]["PreToolUse"], WANTED]
        )
        self.assertEqual(
            {k: v for k, v in merged.items() if k != "hooks"},
            {"permissions": OWN["permissions"], "env": {"FOO": "1"}},
        )
        self.assertEqual(merged["hooks"]["PostToolUse"], OWN["hooks"]["PostToolUse"])
        self.assertEqual(claude_code.merge(merged, WANTED), merged)
        self.assertEqual(claude_code.merge(merged, None), OWN)
        self.assertEqual(claude_code.merge(OWN, None), OWN)
        self.assertEqual(
            claude_code.merge({"hooks": {"PreToolUse": [WANTED]}}, None), {}
        )

    def test_a_stale_or_shared_entry_is_replaced_and_the_checkouts_hook_kept(self):
        stale = {"matcher": "Bash", "hooks": [{**WANTED["hooks"][0], "timeout": 60}]}
        shared = {
            "matcher": "Bash",
            "hooks": [
                {"type": "command", "command": "./mine.sh"},
                {**WANTED["hooks"][0], "timeout": 5},
            ],
        }
        merged = claude_code.merge({"hooks": {"PreToolUse": [stale, shared]}}, WANTED)
        self.assertEqual(
            merged["hooks"]["PreToolUse"],
            [
                {
                    "matcher": "Bash",
                    "hooks": [{"type": "command", "command": "./mine.sh"}],
                },
                WANTED,
            ],
        )
        # The one it renders, wherever the checkout moved it, stays where it is.
        doc = {"hooks": {"PreToolUse": [WANTED, *OWN["hooks"]["PreToolUse"]]}}
        self.assertEqual(claude_code.merge(doc, WANTED), doc)

    def test_a_shape_it_cannot_merge_into_is_exit_2(self):
        for doc in ([], {"hooks": []}, {"hooks": {"PreToolUse": {}}}):
            with self.subTest(doc=doc), self.assertRaises(ConfigError):
                claude_code.merge(doc, WANTED)


# --- the module in a checkout --------------------------------------------------------------


class ClaudeCase(KitCase):
    """A kit bundle on ``recommended`` (python-lint renders .pre-commit-config.yaml),
    with ``claude-code`` turned on."""

    product = KIT_ON
    on = "claude-code.enable = true\n"

    def setUp(self) -> None:
        super().setUp()
        self.table(self.on)
        self.commit()

    def plan(self) -> engine.Plan:
        return engine.build(self.product, self.root)

    def synced(self) -> None:
        code, _, err = self.fn("sync", "--write")
        self.assertEqual(code, 0, err)
        self.fake_locks()
        self.commit("synced")
        code, out = self.check()
        self.assertEqual(code, 0, out)

    def sync(self) -> tuple[int, str]:
        code, out, err = self.fn("sync", "--write")
        return code, out + err

    def executable(self, rel: str) -> bool:
        return bool((self.root / rel).stat().st_mode & 0o100)

    def turn(self, to: str) -> None:
        self.write(self.config, self.read(self.config).replace(self.on, to))


class TestModule(ClaudeCase):
    def test_sync_renders_both_files_and_the_gitignore_lines(self):
        self.synced()
        self.assertEqual(self.read(SCRIPT), rendered_script())
        self.assertTrue(
            self.read(SCRIPT).startswith("#!/usr/bin/env bash\n# kit-nix:managed")
        )
        self.assertTrue(self.executable(SCRIPT))
        self.assertEqual(git(self.root, "ls-files", "-s", SCRIPT).split()[0], "100755")
        self.assertEqual(
            json.loads(self.read(SETTINGS)), {"hooks": {"PreToolUse": [WANTED]}}
        )
        self.assertIn("\n/.claude/settings.local.json\n", self.read(".gitignore"))
        before = self.snapshot()
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.snapshot(), before, "a second sync changed bytes")

    def test_the_context_value(self):
        value = self.plan().ctx.claude_code
        self.assertTrue(value.live)
        self.assertEqual(value.gitignore, claude_code.GITIGNORE)
        self.assertEqual(
            (value.cli, value.env, value.docs),
            ("kit-nix", "KIT_NIX_PREK_OUT", KIT.identity.docs_url),
        )

    def test_timeout_is_a_parameter(self):
        self.table("claude-code.timeout = 900\n")
        self.synced()
        hook = json.loads(self.read(SETTINGS))["hooks"]["PreToolUse"][0]["hooks"][0]
        self.assertEqual(hook["timeout"], 900)

    def test_a_lost_executable_bit_is_drift_sync_restores(self):
        self.synced()
        (self.root / SCRIPT).chmod(0o644)
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{SCRIPT} (whole): {engine.NOT_EXECUTABLE}", out)
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertIn(f"sync: + {SCRIPT}", out)
        self.assertEqual((self.root / SCRIPT).stat().st_mode & 0o777, 0o755)
        self.assertEqual(self.check()[0], 0)

    def test_check_reports_the_missing_bit_as_json(self):
        self.synced()
        (self.root / SCRIPT).chmod(0o600)
        code, out, _ = self.fn("sync", "--check", "--format", "json")
        self.assertEqual(code, 1, out)
        files = {f["path"]: f for f in json.loads(out)["files"]}
        self.assertEqual(files[SCRIPT]["problem"], engine.NOT_EXECUTABLE)
        self.assertEqual(files[SCRIPT]["module"], "claude-code")
        self.sync()
        # x wherever r: a file only its owner reads gets only the owner's bit.
        self.assertEqual((self.root / SCRIPT).stat().st_mode & 0o777, 0o700)

    def test_an_edited_script_is_drift(self):
        self.synced()
        self.write(SCRIPT, self.read(SCRIPT).replace("exit 2", "exit 0"))
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{SCRIPT} (whole): differs", out)

    def test_the_checkouts_own_settings_stay(self):
        self.write(SETTINGS, json.dumps(OWN, indent=2) + "\n")
        self.commit()
        self.synced()
        doc = json.loads(self.read(SETTINGS))
        self.assertEqual(claude_code.merge(doc, None), OWN)
        self.assertEqual(doc["hooks"]["PreToolUse"][-1], WANTED)
        # Removing the hook by hand is drift; sync puts it back and keeps the rest.
        self.write(SETTINGS, json.dumps(OWN) + "\n")
        code, out = self.check()
        self.assertEqual(code, 1, out)
        self.assertIn(f"{SETTINGS} (json-merge): managed keys differ", out)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(json.loads(self.read(SETTINGS)), doc)

    def test_turning_it_off_retracts_and_back_on_restores(self):
        self.write(SETTINGS, json.dumps(OWN, indent=2) + "\n")
        self.commit()
        self.synced()
        before = self.snapshot()
        self.turn("")
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.root / SCRIPT).exists())
        self.assertEqual(json.loads(self.read(SETTINGS)), OWN)
        self.assertNotIn("settings.local.json", self.read(".gitignore"))
        self.commit()
        self.assertEqual(self.check()[0], 0)
        self.table(self.on)
        self.assertEqual(self.sync()[0], 0)
        self.assertEqual(self.snapshot(), before)
        self.assertTrue(self.executable(SCRIPT))

    def test_a_settings_file_that_held_only_the_hook_goes(self):
        self.synced()
        self.turn("claude-code.enable = false\n")
        code, out = self.sync()
        self.assertEqual(code, 0, out)
        self.assertFalse((self.root / SETTINGS).exists())
        self.assertFalse((self.root / SCRIPT).exists())
        self.commit()
        self.assertEqual(self.check()[0], 0)

    def test_invalid_settings_while_on_is_exit_2(self):
        self.write(SETTINGS, '{"hooks": []}\n')
        self.commit()
        code, out = self.sync()
        self.assertEqual(code, 2, out)
        self.assertIn("hooks is not an object", out)


class TestOffByDefault(ClaudeCase):
    on = ""

    def test_recommended_renders_nothing_and_leaves_the_checkouts_settings(self):
        self.write(SETTINGS, '{"hooks": []}\n')
        self.commit()
        self.synced()
        self.assertFalse((self.root / SCRIPT).exists())
        self.assertEqual(self.read(SETTINGS), '{"hooks": []}\n')
        self.assertNotIn("settings.local.json", self.read(".gitignore"))
        self.assertEqual(self.plan().ctx.claude_code.gitignore, "")


class TestNothingToRun(ClaudeCase):
    """On over a profile whose .pre-commit-config.yaml is not live, the hook has nothing
    to run: neither file renders (the .gitignore lines do, with the module)."""

    profile = "minimal"

    def test_minimal(self):
        self.synced()
        self.assertFalse(self.plan().ctx.claude_code.live)
        self.assertFalse((self.root / ".pre-commit-config.yaml").exists())
        self.assertFalse((self.root / SCRIPT).exists())
        self.assertFalse((self.root / SETTINGS).exists())
        self.assertIn("/.claude/settings.local.json\n", self.read(".gitignore"))

    def test_the_checkouts_own_config_does_not_count_where_the_product_manages_it(self):
        self.write(".pre-commit-config.yaml", "repos: []\n")
        self.commit()
        self.assertFalse(self.plan().ctx.claude_code.live)


STUB_ON = opted_in(STUB, "stub")


class TestLiveWhereTheProductManagesNoConfig(CheckoutCase):
    """A product whose manifest renders no .pre-commit-config.yaml: the module is live
    while the checkout tracks one of its own."""

    product = STUB_ON

    def setUp(self) -> None:
        super().setUp()
        self.table("claude-code.enable = true\n")
        self.commit()

    def test_a_tracked_config_makes_it_live(self):
        plan = engine.build(STUB_ON, self.root)
        self.assertFalse(plan.ctx.claude_code.live)
        self.assertNotIn(SCRIPT, {i.path for i in plan.items})
        self.write(".pre-commit-config.yaml", "repos: []\n")
        self.commit()
        plan = engine.build(STUB_ON, self.root)
        self.assertTrue(plan.ctx.claude_code.live)
        self.assertEqual(
            {i.path: i.problem for i in plan.items if i.module == "claude-code"},
            {SCRIPT: "missing", SETTINGS: "missing"},
        )
        script = rendered_script(STUB_ON)
        self.assertIn("command -v stub-nix >/dev/null", script)
        self.assertIn('STUB_NIX_PREK_OUT=$tmp/prek.out "${prefix[@]}"', script)


# --- the hook script ----------------------------------------------------------------------

FAKE_PREK = """
# Records each run; with PREK_FAIL set, fails like a license-header hook.
{ printf 'prek'; printf ' %s' "$@"; echo; } >> "$PREK_LOG"
prev=""
for a in "$@"; do
	if [ "$prev" = --commit-msg-filename ]; then { echo "message:"; cat "$a"; } >> "$PREK_LOG"; fi
	prev=$a
done
if [ -n "${PREK_STAMP:-}" ] && [ "${4:-}" = --files ]; then
	# Like a license-header hook on a new file: it adds the header, and prek, which only
	# asks `git diff`, does not see the untracked file change.
	printf '# License\\n' | cat - "$PREK_STAMP" > "$PREK_STAMP.new" && mv "$PREK_STAMP.new" "$PREK_STAMP"
fi
if [ -n "${PREK_FAIL:-}" ]; then
	echo "license-header...........................................................Failed"
	echo "- hook id: license-header"
	echo "new.py: missing license header"
	exit 1
fi
echo "all hooks passed"
"""


class TestTheTemplate(unittest.TestCase):
    def test_the_header_line_docs_line_and_names(self):
        script = rendered_script()
        lines = script.split("\n")
        self.assertEqual(lines[0], "#!/usr/bin/env bash")
        self.assertEqual(lines[1] + "\n", rendering.header(KIT_ON, "shell", False))
        self.assertIn(f"\n# Docs: {KIT.identity.docs_url}\n\nSEP=", script)
        self.assertNotIn("# Docs:", rendered_script(docs=""))
        self.assertIn("#   .claude/hooks/prek-pre-commit.sh --parse", script)
        self.assertNotIn("{%", script)
        self.assertNotIn("{{", script)

    @unittest.skipUnless(shutil.which("shellcheck"), "needs shellcheck")
    def test_shellcheck(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "prek-pre-commit.sh"
            for docs in ("", KIT.identity.docs_url):
                path.write_text(rendered_script(docs=docs))
                r = subprocess.run(
                    ["shellcheck", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(r.returncode, 0, r.stdout + r.stderr)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class TestHookScript(unittest.TestCase):
    """The rendered script, run as Claude Code runs it, against a fake prek on PATH (with
    the product's command beside it: the dev shell)."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        self.script = tmp / "prek-pre-commit.sh"
        self.script.write_text(rendered_script())
        self.bin = tmp / "bin"
        self.bin.mkdir()
        # A build sandbox has no /usr/bin/env: the fakes name bash by its path.
        shebang = f"#!{shutil.which('bash')}"
        (self.bin / "prek").write_text(shebang + FAKE_PREK)
        (self.bin / KIT.identity.cli).write_text(shebang + "\n")
        for f in self.bin.iterdir():
            f.chmod(0o755)
        self.log = tmp / "prek.log"
        self.repo = tmp / "repo"
        self.repo.mkdir()
        git(self.repo, "init", "-q")
        for rel, text in {
            ".pre-commit-config.yaml": "repos: []\n",
            ".gitignore": "ignored.py\n",
            "kept.py": "a\n",
            "gone.py": "b\n",
            "edited.py": "c\n",
        }.items():
            (self.repo / rel).write_text(text)
        git(self.repo, "add", "-A")
        git(self.repo, "commit", "-qm", "init")
        (self.repo / "gone.py").unlink()
        (self.repo / "edited.py").write_text("c2\n")
        (self.repo / "new.py").write_text("n\n")
        (self.repo / "ignored.py").write_text("i\n")
        (self.repo / "staged.py").write_text("s\n")
        git(self.repo, "add", "staged.py")

    def run_hook(
        self,
        command: str,
        *,
        fail: bool = False,
        path: str | None = None,
        cwd: Path | None = None,
        stamp: str | None = None,
    ) -> subprocess.CompletedProcess:
        payload = {
            "session_id": "s",
            "cwd": str(cwd or self.repo),
            "hook_event_name": "PreToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": command, "description": "x"},
        }
        env = {
            **os.environ,
            "PATH": path
            if path is not None
            else f"{self.bin}{os.pathsep}{os.environ['PATH']}",
            "PREK_LOG": str(self.log),
            "TMPDIR": self._tmp.name,
        }
        env.pop("PREK_FAIL", None)
        env.pop("PREK_STAMP", None)
        if stamp:
            env["PREK_STAMP"] = str(self.repo / stamp)
        if fail:
            env["PREK_FAIL"] = "1"
        return subprocess.run(
            ["bash", str(self.script)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            cwd=self._tmp.name,
            check=False,
        )

    def runs(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def parse(self, command: str) -> str:
        return subprocess.run(
            ["bash", str(self.script), "--parse", "--cwd", "/w", "--command", command],
            capture_output=True,
            text=True,
            check=True,
        ).stdout

    def test_help_prints_the_header_comment(self):
        out = subprocess.run(
            ["bash", str(self.script), "--help"],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        self.assertTrue(out.startswith("kit-nix:managed"), out)
        self.assertIn("Claude Code's PreToolUse hook for Bash", out)
        self.assertIn("Docs: ", out)

    def test_which_commands_are_commits(self):
        heredoc = (
            'git commit -m "$(cat <<\'EOF\'\nfix(sync): keep (parens), "quotes" and'
            ' $HOME\n\nBody.\nEOF\n)"'
        )
        cases = {
            'git commit -m "fix: x"': "commit dir=/w files=staged message=text\n| fix: x\n",
            'git add -A && git commit -m "a" -m "b"': (
                "commit dir=/w files=all message=text\n| a\n| \n| b\n"
            ),
            "git -C sub commit -am wip": "commit dir=/w/sub files=all message=text\n| wip\n",
            "cd app && git commit": "commit dir=/w/app files=staged message=none\n",
            "git -c core.hooksPath=/dev/null --no-pager commit --no-verify -qm ok": (
                "commit dir=/w files=staged message=text\n| ok\n"
            ),
            "FOO=1 git commit file.py -m x": "commit dir=/w files=all message=text\n| x\n",
            "git commit -m x -- a.py": "commit dir=/w files=all message=text\n| x\n",
            'git commit -m "$MSG"': "commit dir=/w files=staged message=unknown\n",
            "git commit -F missing.txt": "commit dir=/w files=staged message=unknown\n",
            "git commit -F - <<'EOF'\nchore: stdin\nEOF": (
                "commit dir=/w files=staged message=text\n| chore: stdin\n"
            ),
            "git commit --amend --no-edit": "commit dir=/w files=staged message=none\n",
            "git commit --fixup HEAD": "commit dir=/w files=staged message=none\n",
            heredoc: (
                "commit dir=/w files=staged message=text\n| fix(sync): keep (parens),"
                ' "quotes" and $HOME\n| \n| Body.\n'
            ),
            '(cd x; git commit -m "a;b") 2>&1 | tail -3': (
                "commit dir=/w/x files=staged message=text\n| a;b\n"
            ),
            # Not commits.
            "git commit-tree HEAD^{tree}": "",
            'echo "git commit -m x"': "",
            "cat <<EOF\ngit commit -m x\nEOF": "",
            "git log --grep commit": "",
            "ls # git commit": "",
        }
        for command, want in cases.items():
            with self.subTest(command=command):
                self.assertEqual(self.parse(command), want)

    def test_a_chained_add_checks_every_changed_file(self):
        r = self.run_hook('git add -A && git commit -m "fix: x"')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout, "")
        files, msg = self.runs()[0], self.runs()[1:]
        self.assertEqual(
            files, "prek run --color never --files staged.py edited.py new.py"
        )
        self.assertEqual(
            msg,
            [
                (
                    "prek run --color never --stage commit-msg --commit-msg-filename"
                    f" {msg[0].rsplit(' ', 1)[1]}"
                ),
                "message:",
                "fix: x",
            ],
        )

    def test_a_plain_commit_checks_the_staged_files(self):
        r = self.run_hook("git commit --amend --no-edit")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.runs(), ["prek run --color never --files staged.py"])

    def test_a_failure_blocks_with_prek_output_whatever_no_verify_says(self):
        r = self.run_hook('git add -A && git commit --no-verify -m "fix: x"', fail=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn("license-header", r.stderr)
        self.assertIn("new.py: missing license header", r.stderr)
        self.assertIn("`git add` them again", r.stderr)
        self.assertIn("Don't bypass the hooks with --no-verify", r.stderr)
        self.assertNotIn("prek ran outside the dev shell", r.stderr)

    def test_outside_the_dev_shell_the_failure_says_what_was_skipped(self):
        # prek on PATH without the product's command: "bare".
        (self.bin / KIT.identity.cli).unlink()
        r = self.run_hook('git add -A && git commit -m "fix: x"', fail=True)
        self.assertEqual(r.returncode, 2)
        self.assertIn(
            "(prek ran outside the dev shell; hooks that need kit-nix were skipped.)",
            r.stderr,
        )

    def test_a_hook_that_rewrites_a_new_file_fails_even_when_prek_passes(self):
        r = self.run_hook('git add -A && git commit -m "fix: x"', stamp="new.py")
        self.assertEqual(r.returncode, 2, r.stderr)
        self.assertIn("The hooks rewrote: new.py", r.stderr)
        self.assertTrue((self.repo / "new.py").read_text().startswith("# License"))

    def test_other_commands_and_other_repositories_are_left_alone(self):
        for command in (
            "ls -la",
            "git status",
            "git commit-tree x",
            'echo "git commit"',
        ):
            with self.subTest(command=command):
                r = self.run_hook(command, fail=True)
                self.assertEqual((r.returncode, r.stdout, r.stderr), (0, "", ""))
        plain = Path(self._tmp.name) / "plain"
        plain.mkdir()
        git(plain, "init", "-q")
        (plain / "x.py").write_text("x\n")
        r = self.run_hook("git add -A && git commit -m x", fail=True, cwd=plain)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(
            self.runs(),
            [],
            "a repository without .pre-commit-config.yaml is not checked",
        )

    def test_nothing_to_check_runs_nothing(self):
        git(self.repo, "reset", "-q", "--hard")
        git(self.repo, "clean", "-qfd")
        r = self.run_hook("git commit --allow-empty --no-edit", fail=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.runs(), [])

    def test_without_prek_or_a_dev_shell_it_warns_and_lets_the_commit_run(self):
        bare = Path(self._tmp.name) / "bare"
        bare.mkdir()
        for tool in ("bash", "git", "cat", "mktemp", "rm", "tail"):
            found = shutil.which(tool)
            if found:
                (bare / tool).symlink_to(found)
        r = self.run_hook(
            'git add -A && git commit -m "fix: x"', fail=True, path=str(bare)
        )
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(
            "no prek, direnv or nix on PATH", json.loads(r.stdout)["systemMessage"]
        )


if __name__ == "__main__":
    unittest.main()
