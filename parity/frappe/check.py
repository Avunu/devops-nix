"""The frappe parity harness (standards/DESIGN.md §11.3): standards-core, given the
string values frappe-nix will pass, against frappe-nix-tools' own output.

Usage, from the repository root (frappe-nix-tools needs Python 3.12 or later)::

    PYTHONDONTWRITEBYTECODE=1 uv run --no-project --python 3.12 \\
        --with-editable standards --with click --with rich \\
        python parity/frappe/check.py /path/to/frappe-nix

The frappe-nix checkout is read only: its tools are imported from
``py/frappe_nix_tools``, and no byte code is written there.

It imports frappe-nix's own product (``frappe_nix_tools.product.PRODUCT``, from its
stage F1 on). The config, profile and pin-path comparisons below run the core with it.
The others need parts frappe-nix has not moved yet (discovery and template hooks,
handlers, its manifest: stage F3; gates and labels: F4), so they run a stand-in: the
core's stub product with the real product's identity, markers and rollout workflow,
and the first-opt-in texts, gates and labels below. Against a frappe-nix without a
product (before F1), the stand-in takes those values from frappe-nix's own constants
and stands in for the config, profile and pin-path comparisons too. It compares, for
what the core ships so far (DESIGN §12: stages 3, 4 and 8):

- **header lines**: ``render.header`` for every header kind, with and without a local
  region, with and without a note, byte for byte;
- **report formats**: ``report.render`` of the same findings in ``text`` and ``json``
  (and ``github`` up to its random stop-commands token), byte for byte;
- **sync --check --format json**: on a directory that is no checkout, the whole error
  report; on an opted-in fixture, the key order of the document and of each file;
- **profile show --format json**: the key order of the document, the ``profile``
  table, and the order of the ``config`` keys both products have;
- **first-opt-in refusal**: an opted-in fixture with its own ``flake.nix`` and
  ``.envrc``; for each, ``sync --check --format json``'s file entry (path, strategy,
  module, exit) and its problem text up to the replacement diff, byte for byte, and the
  diff's header lines (the diffs themselves differ: the two products render different
  files).

- **repo-policy** (stage 8): ``repo_policy.for_target`` with the frappe product
  against frappe-nix-tools' ``repo_policy.for_app``, on the same resolved
  configuration, for both phases and a range of ``repo-policy``/``releases`` values,
  gate sets and documentation URLs: the settings, the labels and every ruleset, equal
  as data; and ``bypass_actors`` for frappe's two forms.

- **--help** (stage 9): the frappe product built with frappe-nix's help texts (each
  description, flag help and command-list line of frappe's parser, as
  ``Product.help``), frappe's own extra commands (``Command`` entries over its other
  command modules, sorted by module name) and its sync flags (``sync.add_arguments``
  after ``--only``): ``<cli> --help`` and the ``--help`` of every core command and
  subcommand frappe has, byte for byte. ``repo --help`` is compared without the core's
  new ``targets`` line and ``ci --help`` without its new ``bump`` and
  ``apply-relock-patch`` lines. frappe's own ``ci`` step (``relock-doctypes``) is
  registered through ``ci.extra_steps``, a stand-in copied from frappe's parser and
  placed after the step frappe lists before it, so ``ci --help`` checks the seam places
  it as frappe does; ``verify-rollout-patch`` and ``rollout-contract`` are core steps
  (DESIGN §16.B). The ``ci`` steps take new flags (``--engine-repo``, ``--param``, ``--set``), so
  for each step frappe has the comparison is that the product has it and accepts every
  one of frappe's flags (through ``ci.arg_aliases``, ``--pilot-assets`` as the constant
  alias ``--dispatch-after assets.yml``), the contract its reusable workflows need.

- **auto-merge** (DESIGN §16.A): ``verdict.decide`` with frappe's decision table (§8.3)
  against frappe-nix-tools' ``verdict.decide`` over a matrix of fetch-metadata outputs,
  under both policies and with and without the engine repository; ``nix_verdict`` with
  ``locks``; and ``automerge.apply``/``hold`` on both sides against one fake GitHub:
  the ``gh`` calls (comment texts included), what they print, and the errors.

- **config, profile and pin-path** (frappe-nix stage F2): on frappe apps under each
  profile shape (built-ins, ``main+tags``, off GitHub, an in-repo org profile, a named
  snapshot, and the errors: an unknown key or built-in, an app-only key in a profile,
  ``listing.publish`` off GitHub), ``config <key>``, ``config`` with no key and every
  ``profile show`` format, ``profile list``, and ``pin-path`` over a flake.lock that
  pins a local tarball (``FRAPPE_NIX_PIN_URL``): fetched, reused, ``--writable``, from
  a subdirectory, and its errors. Exit code, stdout and stderr byte for byte, the core's
  command with the product against frappe-nix-tools' on the same app.

- **rollout bot** (DESIGN §16.B G10): ``repo rollout``'s ``rollout_bot`` with the
  product's ``engine.rollout_workflow`` set to frappe's ``ROLLOUT_WORKFLOW``, against
  frappe-nix-tools' over the same contents-API answers: the bot and the endpoint read.

It prints one line per comparison and exits 1 when any differs.
"""

from __future__ import annotations

import argparse
import contextlib
import copy
import dataclasses
import importlib
import io
import json
import os
import pkgutil
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

HERE = Path(__file__).resolve().parent
STANDARDS = HERE.parents[1] / "standards"
GIT_ENV = {
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_AUTHOR_NAME": "parity",
    "GIT_AUTHOR_EMAIL": "parity@example.org",
    "GIT_COMMITTER_NAME": "parity",
    "GIT_COMMITTER_EMAIL": "parity@example.org",
}


def _imports(frappe_nix: Path) -> None:
    for path in (
        frappe_nix / "py" / "frappe_nix_tools",
        STANDARDS / "tests" / "stubs" / "stub",
    ):
        sys.path.insert(0, str(path))


# frappe-nix's first-opt-in text (its engine's ``_first_opt_in``) as the core's message
# template: the command it names is not ``identity.name``, so it is written inline.
FRAPPE_OPT_IN_MESSAGE = (
    "{path} is the app's own and differs from what frappe-init --app writes: sync would"
    " replace it with the managed file. {hint} then pass --force to replace it. The"
    " replacement:\n{diff}"
)
FRAPPE_OPT_IN_HINT = (
    "Keep custom inputs in the flake.nix `inputs` local region, outputs in"
    " nix/local.nix, systems and caches in [tool.frappe-nix.dev-shell] (direnv lines in"
    " the .envrc `envrc` region),"
)


# frappe-nix's labels (its LABEL_MODULES and repo-settings.json): the core ships the
# first two in its settings file, and the product adds the third.
FRAPPE_LABELS = {
    "dependencies": ("0366d6", "Dependency updates", "dependabot"),
    "needs-review": (
        "d93f0b",
        "Not merged automatically; a person reviews it",
        "dependabot",
    ),
    "screenshots": ("c5def5", "Screenshot refresh from nightly", "screenshots"),
}


def real_product():
    """frappe-nix's own ``Product`` (``frappe_nix_tools.product.PRODUCT``, from stage
    F1), or ``None`` for a frappe-nix that has none yet."""
    try:
        from frappe_nix_tools.product import PRODUCT
    except ImportError:
        return None
    return PRODUCT


def _retyped():
    """Before frappe-nix had a product: its identity, markers and rollout workflow,
    retyped here from the constants its engine uses."""
    import frappe_nix_tools
    from frappe_nix_tools import cli as frappe_cli
    from frappe_nix_tools.commands.repo import rollout as frappe_rollout
    from frappe_nix_tools.common import pyproject as frappe_pyproject
    from standards_core.product import Identity, Markers

    docs_url = frappe_cli.DOCS
    identity = Identity(
        name="frappe-nix",
        cli="frappe-nix",
        distribution="frappe-nix-tools",
        version=frappe_nix_tools.__version__,
        table="frappe-nix",
        env_prefix="FRAPPE_NIX",
        report_key="frappe_nix",
        sync_command="frappe-init --sync",
        opt_in_hint=frappe_pyproject.OPT_IN_HINT,
        docs_url=docs_url,
        description=f"frappe-nix's app standards tools. See {docs_url}.",
    )
    markers = Markers(
        managed="frappe-nix:managed",
        header="frappe-nix:managed — generated by frappe-nix (`frappe-init --sync`);",
        header_local="edit only inside the frappe-nix:local region.",
        local="frappe-nix:local",
        block_begin=">>> frappe-nix: {name} (managed) >>>",
        block_end="<<< frappe-nix: {name} (managed) <<<",
        html_begin="<!-- frappe-nix:begin {name} -->",
        html_end="<!-- frappe-nix:end {name} -->",
    )
    return identity, markers, frappe_rollout.ROLLOUT_WORKFLOW


def frappe_product(real=None):
    """The stand-in for what frappe-nix has not moved onto the core yet: the stub
    product (its hooks, manifest and templates) with frappe-nix's identity, markers and
    rollout workflow, taken from ``real`` (the real PRODUCT) when there is one, and its
    first-opt-in texts, gates and labels (stages F3 and F4)."""
    from types import MappingProxyType

    from frappe_nix_tools.common import repo_policy as frappe_repo_policy
    from standards_core.product import FirstOptIn
    from stub_nix_tools.product import PRODUCT as STUB

    if real is not None:
        identity, markers = real.identity, real.markers
        rollout_workflow = real.engine.rollout_workflow
    else:
        identity, markers, rollout_workflow = _retyped()
    first_opt_in = tuple(
        FirstOptIn(path=path, hint=FRAPPE_OPT_IN_HINT, message=FRAPPE_OPT_IN_MESSAGE)
        for path in ("flake.nix", ".envrc")
    )
    ci = dataclasses.replace(
        STUB.ci,
        gates=tuple(frappe_repo_policy.GATE_ORDER),
        labels=MappingProxyType(FRAPPE_LABELS),
    )
    engine = dataclasses.replace(STUB.engine, rollout_workflow=rollout_workflow)
    return dataclasses.replace(
        STUB,
        identity=identity,
        markers=markers,
        first_opt_in=first_opt_in,
        ci=ci,
        engine=engine,
    )


class Results:
    def __init__(self) -> None:
        self.failed = 0

    def same(self, what: str, core: object, frappe: object) -> None:
        if core == frappe:
            print(f"ok   {what}")
            return
        self.failed += 1
        print(f"FAIL {what}\n  core:   {core!r}\n  frappe: {frappe!r}")


def headers(results: Results, product) -> None:
    from frappe_nix_tools.scaffold import manifest as frappe_manifest
    from frappe_nix_tools.scaffold import render as frappe_render
    from standards_core.scaffold import render

    for kind in frappe_manifest.HEADERS:
        for local in (False, True):
            for note in ("", "(a note)"):
                results.same(
                    f"header {kind} local={local} note={note!r}",
                    render.header(product, kind, local, note),
                    frappe_render.header(kind, local, note),
                )


def reports(results: Results, product) -> None:
    from frappe_nix_tools.common import report as frappe_report
    from standards_core.common import report

    findings = [
        ("a.toml", "whole", "differs from the rendered file", "-x\n+y\n", "lint"),
        ("b,c:d.json", "json-merge", "line one\nline %two", "", ""),
    ]
    engine = {"rev": "a" * 40, "version": product.identity.version}
    for code in (0, 1, 2, 3):
        for fmt in ("text", "json", "github"):
            chosen = findings if code else []
            core = report.render(
                [report.Finding(*f) for f in chosen], fmt, code, engine, product=product
            )
            frappe = frappe_report.render(
                [frappe_report.Finding(*f) for f in chosen], fmt, code, engine
            )
            if fmt == "github":
                token = re.compile(r"[0-9a-f]{32}")
                core, frappe = token.sub("T", core), token.sub("T", frappe)
            results.same(f"report {fmt} exit {code}", core, frappe)


def rollout_bots(results: Results, product) -> None:
    """``repo rollout``'s bot: the core reads ``engine.rollout_workflow`` (frappe's
    ``ROLLOUT_WORKFLOW``) as frappe does, for the same contents-API answers."""
    import base64

    from frappe_nix_tools.commands.repo import rollout as frappe_rollout
    from frappe_nix_tools.common import github as frappe_github
    from standards_core.commands.repo import rollout
    from standards_core.common import github

    def contents(text: str) -> dict:
        return {"content": base64.b64encode(text.encode()).decode()}

    answers = {
        "bot": contents("env:\n  BOT: avunu-release-manager[bot]\n"),
        "not a bot": contents("env:\n  BOT: someone\n"),
        "no env": contents("on: push\n"),
        "not yaml": contents("env: [\n"),
        "missing": None,
        "not base64": {"content": "!!"},
    }
    locked = {"owner": "Avunu", "repo": "frappe-nix"}
    for name, answer in answers.items():
        seen: list[list[str]] = [[], []]

        def fake(i, answer=answer, seen=seen):
            return lambda endpoint: seen[i].append(endpoint) or answer

        with (
            mock.patch.object(github, "get_or_none", side_effect=fake(0)),
            mock.patch.object(frappe_github, "get_or_none", side_effect=fake(1)),
        ):
            core = rollout.rollout_bot(product, locked, "v1.2.0")
            frappe = frappe_rollout.rollout_bot(locked, "v1.2.0")
        results.same(f"repo rollout bot ({name})", (core, seen[0]), (frappe, seen[1]))


def _run(main, argv: list[str], cwd: Path) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    old = Path.cwd()
    try:
        os.chdir(cwd)
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = main(argv)
            except SystemExit as e:
                code = e.code if isinstance(e.code, int) else 1
    finally:
        os.chdir(old)
    return code, out.getvalue(), err.getvalue()


def _git(root: Path, *argv: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *argv],
        check=True,
        capture_output=True,
        env={**os.environ, **GIT_ENV},
    )


FRAPPE_APP = """[project]
name = "demo_app"
description = "A demo app"
requires-python = ">=3.14"
dynamic = ["version"]
dependencies = []

[tool.frappe-nix]
schema = 1
profile = "{profile}"
frappe-major = 16
"""

CORE_UNIT = """[project]
name = "demo_app"
description = "A demo app"
requires-python = ">=3.14"
dynamic = ["version"]
dependencies = []

[tool.frappe-nix]
schema = 1
profile = "{profile}"
major = 16
"""


def _fixture(
    root: Path, text: str, *, frappe: bool, files: dict[str, str] | None = None
) -> Path:
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "develop")
    (root / "pyproject.toml").write_text(text)
    for rel, body in (files or {}).items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(body)
    if frappe:
        (root / "demo_app").mkdir()
        (root / "demo_app" / "__init__.py").write_text('__version__ = "16.0.0"\n')
        (root / "demo_app" / "hooks.py").write_text('app_name = "demo_app"\n')
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "init")
    return root


def commands(results: Results, product, work: Path) -> None:
    from frappe_nix_tools import cli as frappe_cli
    from standards_core import cli

    def core_main(argv: list[str]) -> int:
        return cli.main(product, argv)

    bare = work / "bare"
    bare.mkdir()
    argv = ["sync", "--check", "--format", "json"]
    core = _run(core_main, argv, bare)
    frappe = _run(frappe_cli.main, argv, bare)
    results.same("sync --check --format json outside a checkout", core[:2], frappe[:2])

    for profile in ("minimal", "recommended"):
        app = _fixture(
            work / f"frappe-{profile}",
            FRAPPE_APP.format(profile=profile),
            frappe=True,
        )
        unit = _fixture(
            work / f"core-{profile}", CORE_UNIT.format(profile=profile), frappe=False
        )
        code_c, out_c, err_c = _run(core_main, argv, unit)
        code_f, out_f, err_f = _run(frappe_cli.main, argv, app)
        try:
            doc_c, doc_f = json.loads(out_c), json.loads(out_f)
        except ValueError:
            results.same(f"sync --check json ({profile})", out_c + err_c, out_f + err_f)
            continue
        results.same(f"sync --check json keys ({profile})", list(doc_c), list(doc_f))
        results.same(
            f"sync --check json file keys ({profile})",
            sorted({tuple(f) for f in doc_c["files"]}),
            sorted({tuple(f) for f in doc_f["files"]}),
        )
        results.same(
            f"sync --check json report key ({profile})",
            sorted(doc_c["frappe_nix"]),
            sorted(doc_f["frappe_nix"]),
        )

        show = ["profile", "show", "--format", "json"]
        code_c, out_c, err_c = _run(core_main, show, unit)
        code_f, out_f, err_f = _run(frappe_cli.main, show, app)
        if code_c or code_f:
            results.same(f"profile show ({profile})", (code_c, err_c), (code_f, err_f))
            continue
        doc_c, doc_f = json.loads(out_c), json.loads(out_f)
        results.same(f"profile show keys ({profile})", list(doc_c), list(doc_f))
        results.same(
            f"profile show profile table ({profile})",
            doc_c["profile"],
            doc_f["profile"],
        )
        shared = set(doc_c["config"]) & set(doc_f["config"])
        results.same(
            f"profile show config key order ({profile})",
            [k for k in doc_c["config"] if k in shared],
            [k for k in doc_f["config"] if k in shared],
        )


# --- config, profile and pin-path (frappe-nix stage F2) ---------------------------------

# An org profile in the app's own tree (``profile = "./.standards-profile"``).
ORG_PROFILE = """schema = 1
name = "example"
description = "An example org profile."
extends = "{extends}"
{extra}
[org]
publisher = "Example"
github-owner = "example"
"""

# name: (the [tool.frappe-nix] profile, extra table lines, org profile extends and lines)
CONFIG_APPS = {
    "minimal": ("minimal", "", None),
    "recommended": ("recommended", "", None),
    "main+tags": ("recommended", 'releases.branching = "main+tags"\n', None),
    "gitlab": ("recommended", 'repo = "gitlab.com/example/demo_app"\n', None),
    "gitlab, listing.publish": (
        "recommended",
        'repo = "gitlab.com/example/demo_app"\nlisting.publish = true\n',
        None,
    ),
    "org profile": ("./.standards-profile", "", ("recommended", "")),
    "org profile extends recommended@1.0": (
        "./.standards-profile",
        "",
        ("recommended@1.0", ""),
    ),
    "org profile sets an app-only key": (
        "./.standards-profile",
        "",
        ("recommended", "frappe-major = 16\n"),
    ),
    "org profile extends an unknown built-in": (
        "./.standards-profile",
        "",
        ("nope", ""),
    ),
    "named snapshot recommended@1.0": ("recommended@1.0", "", None),
    "unknown built-in": ("nope", "", None),
    "unknown key": ("recommended", "nope = 1\n", None),
}
CONFIG_ARGVS = (
    ["config", "integration-branch"],
    ["config", "site"],
    ["config", "repo"],
    ["config", "modules.ci"],
    ["config", "profile.name"],
    ["config", "listing.publish"],
    ["config", "releases", "--json"],
    ["config", "nope.nope"],
    ["config"],
    ["profile", "show", "--format", "json"],
    ["profile", "show"],
    ["profile", "show", "--explain"],
    ["profile", "show", "--explain", "--format", "json"],
)


def _config_app(work: Path, label: str, profile: str, extra: str, org) -> Path:
    files = {}
    if org is not None:
        extends, lines = org
        files[".standards-profile/profile.toml"] = ORG_PROFILE.format(
            extends=extends, extra=lines
        )
    root = work / ("config-" + re.sub(r"[^a-z0-9]+", "-", label.lower()))
    return _fixture(
        root / "app",
        FRAPPE_APP.format(profile=profile) + extra,
        frappe=True,
        files=files,
    )


def configuration(results: Results, product, work: Path) -> None:
    """``config`` and ``profile show``/``list``: the core's command with ``product``
    against frappe-nix-tools' on the same app, exit code, stdout and stderr byte for
    byte."""
    from frappe_nix_tools import cli as frappe_cli
    from standards_core import cli

    def core_main(argv: list[str]) -> int:
        return cli.main(product, argv)

    for label, (profile, extra, org) in CONFIG_APPS.items():
        app = _config_app(work, label, profile, extra, org)
        for argv in CONFIG_ARGVS:
            core = _run(core_main, argv, app)
            frappe = _run(frappe_cli.main, argv, app)
            results.same(f"{' '.join(argv)} ({label})", core, frappe)
    app = work / "config-minimal" / "app"
    results.same(
        "profile list",
        _run(core_main, ["profile", "list"], app),
        _run(frappe_cli.main, ["profile", "list"], app),
    )
    bare = work / "config-bare"
    bare.mkdir()
    _git(bare, "init", "-q")
    (bare / "pyproject.toml").write_text('[project]\nname = "demo_app"\n')
    for argv in (["config", "site"], ["profile", "show"]):
        results.same(
            f"{' '.join(argv)} (not opted in)",
            _run(core_main, argv, bare),
            _run(frappe_cli.main, argv, bare),
        )


PIN_REV = "c" * 40


def pin_paths(results: Results, product, work: Path) -> None:
    """``pin-path``: the core's command with ``product`` against frappe-nix-tools'
    over one app whose flake.lock pins a tarball (``FRAPPE_NIX_PIN_URL``), each side
    from an empty pins directory: exit code, stdout and stderr byte for byte."""
    import shutil
    import tarfile

    from frappe_nix_tools import cli as frappe_cli
    from standards_core import cli
    from standards_core.common import nar

    def core_main(argv: list[str]) -> int:
        return cli.main(product, argv)

    root = work / "pins"
    tree = root / "src" / f"semgrep-rules-{PIN_REV}"
    (tree / "rules").mkdir(parents=True)
    (tree / "rules" / "a.yml").write_text("rules: []\n")
    (tree / "README.md").write_text("rules\n")
    with tarfile.open(root / "semgrep-rules.tar.gz", "w:gz") as tar:
        tar.add(tree, arcname=tree.name)

    def lock(nar_hash: str) -> str:
        node = {
            "type": "github",
            "owner": "frappe",
            "repo": "semgrep-rules",
            "rev": PIN_REV,
            "narHash": nar_hash,
        }
        return json.dumps(
            {
                "version": 7,
                "root": "root",
                "nodes": {
                    "root": {"inputs": {"frappe-semgrep-rules": "rules"}},
                    "rules": {"locked": node},
                },
            }
        )

    app = root / "app"
    (app / "sub").mkdir(parents=True)
    _git(app, "init", "-q")
    (app / "flake.lock").write_text(lock(nar.nar_hash(tree)))
    (app / "bad.lock").write_text(lock("sha256-" + "A" * 43 + "="))
    url = f"file://{root}/{{repo}}.tar.gz"
    cases = {
        "fetched": (["pin-path", "frappe-semgrep-rules"], app, url),
        "from a subdirectory": (["pin-path", "frappe-semgrep-rules"], app / "sub", url),
        "--writable": (["pin-path", "frappe-semgrep-rules", "--writable"], app, url),
        "unknown input": (["pin-path", "pilot"], app, url),
        "no lock": (
            ["pin-path", "pilot", "--lock", str(app / "missing.lock")],
            app,
            url,
        ),
        "narHash mismatch": (
            ["pin-path", "frappe-semgrep-rules", "--lock", str(app / "bad.lock")],
            app,
            url,
        ),
        "bad URL template": (
            ["pin-path", "frappe-semgrep-rules"],
            app,
            "file:///{nope}",
        ),
    }
    for label, (argv, cwd, pin_url) in cases.items():
        runs = []
        for main in (core_main, frappe_cli.main):
            shutil.rmtree(app / ".dev-dist", ignore_errors=True)
            with mock.patch.dict(os.environ, {"FRAPPE_NIX_PIN_URL": pin_url}):
                runs.append(_run(main, argv, cwd))
        results.same(f"pin-path ({label})", runs[0], runs[1])
    # A tree already there is hashed again and reused.
    shutil.rmtree(app / ".dev-dist", ignore_errors=True)
    runs = []
    with mock.patch.dict(os.environ, {"FRAPPE_NIX_PIN_URL": url}):
        _run(core_main, ["pin-path", "frappe-semgrep-rules"], app)
        for main in (core_main, frappe_cli.main):
            runs.append(_run(main, ["pin-path", "frappe-semgrep-rules"], app))
    results.same("pin-path (reused)", runs[0], runs[1])


OWN_FILES = {
    "flake.nix": '{\n  inputs.x.url = "github:example/x";\n  outputs = _: { };\n}\n',
    ".envrc": "dotenv\nuse flake\n",
}


def first_opt_in(results: Results, product, work: Path) -> None:
    from frappe_nix_tools import cli as frappe_cli
    from standards_core import cli

    def core_main(argv: list[str]) -> int:
        return cli.main(product, argv)

    profile = "recommended"
    app = _fixture(
        work / "frappe-own",
        FRAPPE_APP.format(profile=profile),
        frappe=True,
        files=OWN_FILES,
    )
    unit = _fixture(
        work / "core-own",
        CORE_UNIT.format(profile=profile),
        frappe=False,
        files=OWN_FILES,
    )
    argv = ["sync", "--check", "--format", "json"]
    code_c, out_c, err_c = _run(core_main, argv, unit)
    code_f, out_f, err_f = _run(frappe_cli.main, argv, app)
    results.same("first opt-in: sync --check exit", code_c, code_f)
    try:
        files_c = {f["path"]: f for f in json.loads(out_c)["files"]}
        files_f = {f["path"]: f for f in json.loads(out_f)["files"]}
    except (ValueError, KeyError):
        results.same("first opt-in: sync --check json", out_c + err_c, out_f + err_f)
        return
    for path in OWN_FILES:
        core, frappe = files_c.get(path), files_f.get(path)
        if core is None or frappe is None:
            results.same(f"first opt-in {path}: reported", core, frappe)
            continue
        results.same(
            f"first opt-in {path}: entry",
            (core["strategy"], core["module"]),
            (frappe["strategy"], frappe["module"]),
        )
        text_c, _, diff_c = core["problem"].partition("The replacement:\n")
        text_f, _, diff_f = frappe["problem"].partition("The replacement:\n")
        results.same(f"first opt-in {path}: text", text_c, text_f)
        results.same(
            f"first opt-in {path}: diff header",
            diff_c.splitlines()[:2],
            diff_f.splitlines()[:2],
        )


# Tables over the recommended profile: each repo-policy/releases shape frappe renders.
POLICY_TABLES = {
    "recommended": {},
    "repo-policy values": {
        "repo-policy": {
            "enable": True,
            "required-approvals": 0,
            "merge-methods": ["rebase", "squash"],
            "require-code-owner-review": True,
            "require-thread-resolution": False,
            "delete-branch-on-merge": False,
        }
    },
    "managed parts off": {
        "repo-policy": {
            "manage-default-branch": False,
            "manage-features": False,
            "secret-scanning": False,
        }
    },
    "required checks": {"repo-policy": {"required-checks": ["lint"]}},
    "main+tags": {"releases": {"branching": "main+tags"}},
    "empty tag prefix, user bypass": {
        "releases": {"tag-prefix": ""},
        "repo-policy": {"release-bypass": "user:42"},
    },
    "dependabot off": {"dependabot": {"enable": False}},
    "releases off": {"releases": {"enable": False}},
}
POLICY_GATES = (
    ["pr-policy", "lint", "typecheck", "test", "marketplace"],
    ["test", "lint"],
    [],
)


def repo_policy(results: Results, product) -> None:
    from frappe_nix_tools.common import config as frappe_config
    from frappe_nix_tools.common import repo_policy as frappe_repo_policy
    from standards_core.common import repo_policy as core_repo_policy

    for label, extra in POLICY_TABLES.items():
        table = {
            "schema": 1,
            "profile": "recommended",
            "frappe-major": 16,
            "repo": "example/demo_app",
            **extra,
        }
        doc = {"tool": {"frappe-nix": table}}
        resolved = frappe_config.resolve_doc(doc, on_github=True)
        cfg, modules = resolved.cfg, resolved.modules
        for gates in POLICY_GATES:
            if (
                extra.get("repo-policy", {}).get("required-checks")
                and "lint" not in gates
            ):
                continue
            # Only the release branches the branching makes: main+tags has none (the
            # core also needs the branching's release_pattern for the ruleset).
            branching = cfg.get("releases", {}).get("branching")
            branches = ("version-16", "") if branching == "develop+version" else ("",)
            for phase in ("provisional", "full"):
                for release_branch in branches:
                    for documentation in ("", "https://d.example.org/"):
                        kwargs = {
                            "phase": phase,
                            "release_branch": release_branch,
                            "documentation": documentation,
                        }
                        core = core_repo_policy.for_target(
                            product, cfg, modules, gates, **kwargs
                        )
                        frappe = frappe_repo_policy.for_app(
                            cfg, modules, gates, **kwargs
                        )
                        results.same(
                            f"repo-policy {label}, gates {','.join(gates) or '-'},"
                            f" {phase}, release {release_branch or '-'}, docs"
                            f" {'yes' if documentation else 'no'}",
                            dataclasses.asdict(core),
                            dataclasses.asdict(frappe),
                        )
    for bypass in ("github-actions", "user:42"):
        results.same(
            f"repo-policy bypass_actors {bypass}",
            core_repo_policy.bypass_actors(bypass),
            frappe_repo_policy.bypass_actors(bypass),
        )


# frappe-nix's old ci flags, as the frappe product names them (DESIGN §8.1).
FRAPPE_ARG_ALIASES = {
    "--frappe-nix-repo": "--engine-repo",
    "--docs-patterns": "--param docs-patterns",
    "--frappe-major": "--set frappe-major",
    "--pilot-assets": "--dispatch-after assets.yml",
    "--frappe-nix-lock": "--engine-lock",
}
# The core's sync flags around which frappe-nix adds its own (DESIGN §6.2).
FRAPPE_SYNC_FLAGS = ("--init-listing", "--frappe-version", "--site")


def _subparsers(parser: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _walk(parser: argparse.ArgumentParser, prefix: str = ""):
    """``(path, parser, summary)`` for every subcommand below ``parser``."""
    sub = _subparsers(parser)
    if sub is None:
        return
    summaries = {pseudo.dest: pseudo.help for pseudo in sub._choices_actions}
    for name, child in sub.choices.items():
        path = f"{prefix} {name}".strip()
        yield path, child, summaries.get(name)
        yield from _walk(child, path)


def frappe_ci_steps(frappe_parser: argparse.ArgumentParser) -> tuple:
    """frappe's ``ci`` steps the core does not have, as ``ci.extra_steps``: each a
    stand-in with a copy of frappe's parser (its description, flags and command-list
    line), placed after the step frappe lists before it."""
    from standards_core.ci import CORE_STEPS
    from standards_core.commands import CiStep

    ci = _subparsers(_subparsers(frappe_parser).choices["ci"])
    summaries = {pseudo.dest: pseudo.help for pseudo in ci._choices_actions}
    names = list(ci.choices)
    steps = []
    for i, name in enumerate(names):
        if name in CORE_STEPS:
            continue
        source = ci.choices[name]

        def register(sub, _product, name=name, source=source):
            q = sub.add_parser(
                name,
                help=summaries.get(name),
                description=source.description,
                formatter_class=source.formatter_class,
            )
            for action in source._actions:
                if not isinstance(action, argparse._HelpAction):
                    q._add_action(copy.copy(action))
            q.set_defaults(func=source.get_default("func"))

        steps.append(CiStep(name, register, after=names[i - 1] if i else ""))
    return tuple(steps)


def frappe_help_product(product):
    """The frappe product with frappe-nix's ``--help`` texts, its sync flags, and its
    other commands as extra commands."""
    from frappe_nix_tools import cli as frappe_cli
    from frappe_nix_tools import commands as frappe_commands
    from standards_core import cli
    from standards_core.commands import CORE_COMMANDS, Command

    frappe_parser = frappe_cli.build_parser()
    frappe_sync = _subparsers(frappe_parser).choices["sync"]
    sync_flags = [
        a
        for a in frappe_sync._actions
        if set(a.option_strings) & set(FRAPPE_SYNC_FLAGS)
    ]

    def add_arguments(parser, after):
        if after == "--only":
            for action in sync_flags:
                parser._add_action(copy.copy(action))

    product = dataclasses.replace(
        product,
        sync=dataclasses.replace(product.sync, add_arguments=add_arguments),
        ci=dataclasses.replace(
            product.ci,
            arg_aliases=FRAPPE_ARG_ALIASES,
            extra_steps=frappe_ci_steps(frappe_parser),
        ),
    )

    core_names = {c.name for c in CORE_COMMANDS}
    extra = []
    for module in sorted(
        m.name for m in pkgutil.iter_modules(frappe_commands.__path__)
    ):
        mod = importlib.import_module(f"frappe_nix_tools.commands.{module}")
        scratch = argparse.ArgumentParser().add_subparsers()
        mod.register(scratch)
        names = list(scratch.choices)
        if not names or set(names) & core_names:
            continue
        extra.append(
            Command(names[0], lambda sp, _p, mod=mod: mod.register(sp), sort_key=module)
        )

    # Every key the core's parser takes, then frappe's text for each of them.
    plain = cli.build_parser(product, extra)
    known = {
        key
        for name, sub in _subparsers(plain).choices.items()
        for key in cli._help_keys(name, sub)
    }
    texts: dict[str, str | None] = {}
    for path, sub, summary in _walk(frappe_parser):
        if path.split()[0] not in core_names:
            continue
        candidates = {path: sub.description, f"{path}{cli.SUMMARY}": summary}
        for action in sub._actions:
            if isinstance(action, argparse._SubParsersAction):
                continue
            for flag in action.option_strings or [action.dest]:
                candidates[f"{path} {flag}"] = action.help
        texts.update({k: v for k, v in candidates.items() if k in known})
    from types import MappingProxyType

    return dataclasses.replace(product, help=MappingProxyType(texts)), extra


def _help(parser: argparse.ArgumentParser, path: str) -> str:
    for name in path.split():
        parser = _subparsers(parser).choices[name]
    return parser.format_help()


def _without(text: str, name: str) -> str:
    """``text`` without the command-list line of ``name`` and its continuation lines."""
    out: list[str] = []
    skipping = False
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        indent = len(line) - len(stripped)
        if indent == 4 and stripped.split(" ", 1)[0].rstrip("\n") == name:
            skipping = True
            continue
        if skipping and indent > 4 and stripped.strip():
            continue
        skipping = False
        out.append(line)
    return "".join(out)


def help_texts(results: Results, product) -> None:
    from frappe_nix_tools import cli as frappe_cli
    from standards_core import cli

    product, extra = frappe_help_product(product)
    core = cli.build_parser(product, extra)
    frappe = frappe_cli.build_parser()
    results.same("--help", core.format_help(), frappe.format_help())
    for path, _sub, _summary in _walk(frappe):
        top = path.split()[0]
        if top not in {
            "config",
            "data-path",
            "pin-path",
            "policy",
            "profile",
            "repo",
            "sync",
            "ci",
        }:
            continue
        if top == "ci" and path != "ci":
            core_ci = _subparsers(_subparsers(core).choices["ci"]).choices
            step = path.split()[1]
            if step not in core_ci:
                results.same(f"ci {step}: a step", None, step)
                continue
            frappe_flags = sorted(f for a in _sub._actions for f in a.option_strings)
            missing = [
                f for f in frappe_flags if f not in core_ci[step]._option_string_actions
            ]
            results.same(f"ci {step}: frappe's flags accepted", missing, [])
            continue
        text_c, text_f = _help(core, path), _help(frappe, path)
        if path == "repo":
            text_c = _without(text_c, "targets")
        if path == "ci":
            text_c = _without(_without(text_c, "bump"), "apply-relock-patch")
        results.same(f"{path} --help", text_c, text_f)


# frappe-nix's §4.5 decision table as the core's rules (DESIGN §8.3, §16.A G5).
FRAPPE_ENGINE_REPO = "Avunu/frappe-nix"
FRAPPE_METADATA = (
    # (ecosystem, update type, group, dependency names, directory)
    (
        "github_actions",
        "version-update:semver-minor",
        "actions",
        "actions/checkout",
        "/",
    ),
    ("github_actions", "", "", "Avunu/frappe-nix", "/"),
    (
        "github_actions",
        "version-update:semver-patch",
        "actions",
        "avunu/frappe-nix/.github/workflows/app-lint.yml, Avunu/frappe-nix",
        "/",
    ),
    (
        "github_actions",
        "version-update:semver-patch",
        "actions",
        "Avunu/frappe-nix/.github/workflows/app-lint.yml, actions/checkout",
        "/",
    ),
    ("github_actions", "", "pilot", "frappe/pilot/.github/workflows/assets.yml", "/"),
    ("github_actions", "", "", "Avunu/frappe-nix-fork", "/"),
    ("github_actions", "", "", "", "/"),
    ("npm_and_yarn", "version-update:semver-minor", "toolchain", "oxlint", "/"),
    ("npm_and_yarn", "version-update:semver-major", "", "typescript", "/"),
    ("npm_and_yarn", "", "frontend", "vue", "/frontend"),
    ("npm_and_yarn", "version-update:semver-patch", "docs", "vitepress", "docs-site/"),
    ("uv", "version-update:semver-patch", "tools", "ruff", "/tools"),
    ("uv", "version-update:semver-major", "", "semgrep", "/tools"),
    ("uv", "", "", "ruff", "/"),
    ("pre_commit", "", "hooks", "https://github.com/pre-commit/hooks", "/"),
    ("pre_commit", "", "test-utils", "https://github.com/x/y", "/"),
    ("pre_commit", "", "", "https://github.com/agritheory/test_utils", "/"),
    ("pre_commit", "", "", "https://github.com/x/y", "/"),
    ("pre_commit", "", "", "", "/"),
    ("nix", "", "flake-inputs", "nixpkgs", "/"),
    ("nix", "", "", "frappe-nix", "/"),
    ("nix", "", "", "nixpkgs, standards-profile", "/"),
    ("submodules", "", "", "vendor/lib", "/"),
    ("cargo", "version-update:semver-patch", "", "serde", "/"),
)


def frappe_decision_table() -> tuple:
    from standards_core.ci.verdict import DecisionRule

    return (
        DecisionRule("github_actions", "close", names=("$engine",), every_name=True),
        DecisionRule("github_actions", "review", sticky=True),
        DecisionRule("npm_and_yarn", "review", directories=("/docs-site",)),
        DecisionRule("npm_and_yarn", "auto", update="minor-patch"),
        DecisionRule("uv", "auto", update="minor-patch"),
        DecisionRule("pre_commit", "review", groups=("test-utils",)),
        DecisionRule("pre_commit", "review", names=("*agritheory/test_utils*",)),
        DecisionRule("pre_commit", "auto", groups=("hooks",)),
        DecisionRule("pre_commit", "auto", ungrouped_named=True),
        DecisionRule("nix", "close", names=("$rollout-inputs",)),
        DecisionRule("nix", "relock"),
        DecisionRule("submodules", "auto"),
    )


class _Recorder:
    """One fake GitHub for both products: REST answers from ``routes``, ``gh`` answers
    by argv prefix from ``answers``; every ``gh`` call is recorded."""

    def __init__(self, base, routes=None, answers=None):
        class Fake(base):
            def request(inner, method, endpoint, body=None, paginate=False):
                answer = (routes or {}).get((method, endpoint))
                if answer is None:
                    raise self.error(f"no route for {method} {endpoint}", 404)
                return 200, answer

            def cli(inner, *args):
                self.calls.append(args)
                for prefix, result in (answers or {}).items():
                    if args[: len(prefix)] == prefix:
                        return self.result(*result)
                return self.result(0, "", "")

        self.transport = Fake()
        self.calls: list[tuple[str, ...]] = []


def _automerge_run(github, fn, routes=None, answers=None):
    """``fn()`` against a fake GitHub on ``github``: (calls, printed, error)."""
    rec = _Recorder(github.Transport, routes, answers)
    rec.error = github.GitHubError
    rec.result = github.Result
    previous = github.use(rec.transport)
    out = io.StringIO()
    error = None
    try:
        with contextlib.redirect_stdout(out):
            try:
                fn()
            except Exception as e:  # noqa: BLE001 — compared, not handled
                error = f"{type(e).__name__}: {e}"
    finally:
        github.use(previous)
    return rec.calls, out.getvalue(), error


def automerge_parity(results: Results, product) -> None:
    from frappe_nix_tools.ci import automerge as frappe_automerge
    from frappe_nix_tools.ci import verdict as frappe_verdict
    from frappe_nix_tools.common import github as frappe_github
    from standards_core.ci import automerge, verdict
    from standards_core.common import github

    # The engine input names frappe's rollout inputs and its pins' comment.
    product = dataclasses.replace(
        product,
        engine=dataclasses.replace(product.engine, flake_input="frappe-nix"),
        ci=dataclasses.replace(product.ci, decision_table=frappe_decision_table()),
    )
    docs = ["frappe/docs-*"]
    for meta in FRAPPE_METADATA:
        core, frappe = [], []
        for policy in verdict.POLICIES:
            for engine in ("", FRAPPE_ENGINE_REPO):
                eco, update, group, names, directory = meta
                core.append(
                    verdict.decide(
                        product, eco, update, group, names, directory,
                        params={"docs-patterns": docs}, engine_repo=engine,
                        policy=policy,
                    )
                )  # fmt: skip
                frappe.append(
                    frappe_verdict.decide(
                        eco, update, group, names, directory, docs, engine, policy
                    )
                )
        results.same(f"verdict {' | '.join(meta)}", core, frappe)
    for state in ("empty", "patch", "rollout-input-moved", ""):
        for locks in ("", "ok", "needs-review"):
            results.same(
                f"nix_verdict {state or '-'} locks={locks or '-'}",
                verdict.nix_verdict(state, locks),
                frappe_verdict.nix_verdict(state, locks),
            )

    pr, repo, gates = "https://github.com/o/r/pull/7", "o/r", ["lint", "test"]
    protected = {
        ("GET", f"repos/{repo}/rules/branches/develop"): [
            {
                "type": "required_status_checks",
                "parameters": {
                    "required_status_checks": [{"context": f"ci / {g}"} for g in gates]
                },
            }
        ],
        ("GET", f"repos/{repo}/branches/develop"): {"protected": False},
    }
    refused = {("pr", "merge", "--disable-auto"): (1, "", "forbidden")}
    on = {("pr", "view"): (0, json.dumps({"autoMergeRequest": {"m": 1}}), "")}
    off = {("pr", "view"): (0, json.dumps({"autoMergeRequest": None}), "")}
    common = {
        "pr_url": pr,
        "repo": repo,
        "integration": "develop",
        "gates": gates,
        "merge_method": "squash",
    }
    pins = ["Avunu/frappe-nix/.github/workflows/app-lint.yml"]
    cases = {
        "review": ({"decision": "review"}, {}, {}),
        "auto, protected": ({"decision": "auto", "head_sha": "a" * 40}, protected, {}),
        "auto, unprotected": ({"decision": "auto"}, {}, {}),
        "auto, merge refused": (
            {"decision": "auto"},
            protected,
            {("pr", "merge", "--auto"): (1, "", "not allowed")},
        ),
        "relock empty, locks ok": (
            {"decision": "relock", "relock_state": "empty", "locks": "ok"},
            protected,
            {},
        ),
        "relock empty, locks needs-review": (
            {"decision": "relock", "relock_state": "empty", "locks": "needs-review"},
            protected,
            {},
        ),
        "relock patch": ({"decision": "relock", "relock_state": "patch"}, {}, {}),
        "close nix": (
            {"decision": "close", "ecosystem": "nix", "moved": ["frappe-nix"]},
            {},
            {},
        ),
        "close nix, nothing named": ({"decision": "close", "ecosystem": "nix"}, {}, {}),
        "close engine pins": (
            {"decision": "close", "ecosystem": "github_actions", "moved": pins},
            {},
            {},
        ),
        "close engine pins, nothing named": (
            {"decision": "close", "ecosystem": "github_actions"},
            {},
            {},
        ),
        "review, disarm refused, off": ({"decision": "review"}, {}, {**refused, **off}),
        "review, disarm refused, on": ({"decision": "review"}, {}, {**refused, **on}),
    }
    for label, (kwargs, routes, answers) in cases.items():
        kwargs = {**common, **kwargs}
        decision = kwargs.pop("decision")
        core = _automerge_run(
            github,
            lambda d=decision, k=kwargs: automerge.apply(product, d, **k),
            routes,
            answers,
        )
        frappe = _automerge_run(
            frappe_github,
            lambda d=decision, k=kwargs: frappe_automerge.apply(d, **k),
            routes,
            answers,
        )
        results.same(f"automerge {label}", core, frappe)
    for answers in ({}, {**refused, **on}):
        results.same(
            f"hold{' (disarm refused)' if answers else ''}",
            _automerge_run(
                github,
                lambda: automerge.hold(product, pr, repo, "a reason"),
                {},
                answers,
            ),
            _automerge_run(
                frappe_github,
                lambda: frappe_automerge.hold(pr, repo, "a reason"),
                {},
                answers,
            ),
        )


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    frappe_nix = Path(argv[0]).resolve()
    if not (frappe_nix / "py" / "frappe_nix_tools" / "frappe_nix_tools").is_dir():
        print(f"{frappe_nix} is not a frappe-nix checkout", file=sys.stderr)
        return 2
    _imports(frappe_nix)
    for key in ("FRAPPE_NIX_ALLOW_SKEW", "FRAPPE_NIX_URL_OVERRIDE", "CI"):
        os.environ.pop(key, None)
    # argparse wraps to the terminal: one width for both products.
    os.environ["COLUMNS"] = "100"
    os.environ.update(GIT_ENV)
    real = real_product()
    product = frappe_product(real)
    print(
        "product: frappe_nix_tools.product.PRODUCT"
        if real is not None
        else "product: the stub with frappe-nix's values (frappe-nix has no PRODUCT)"
    )
    results = Results()
    headers(results, product)
    reports(results, product)
    repo_policy(results, product)
    help_texts(results, product)
    automerge_parity(results, product)
    rollout_bots(results, product)
    with tempfile.TemporaryDirectory() as tmp:
        commands(results, product, Path(tmp))
        first_opt_in(results, product, Path(tmp))
        configuration(results, real or product, Path(tmp))
        pin_paths(results, real or product, Path(tmp))
    print(f"{'FAIL' if results.failed else 'ok'}: {results.failed} difference(s)")
    return 1 if results.failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
