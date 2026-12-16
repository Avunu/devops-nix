"""The ``claude-code`` optional core module (DESIGN §4.2, §16.C).

Claude Code's PreToolUse hook that runs the checkout's prek hooks before a
``git commit``: ``.claude/hooks/prek-pre-commit.sh`` (a whole, executable file) and its
one hook group in ``.claude/settings.json``. A product opts in with
``Modules.core_optional``; the module's manifest fragment is
``standards_core/data/manifest.d/claude-code.json`` and its template
``templates/claude-code/prek-pre-commit.sh``.

The entries are live while ``.pre-commit-config.yaml`` is (``live``): there is nothing for
the hook to run without it. The module's context value (``context``, the ``claude_code``
key) carries that condition, the text the template fills in, and the ``.gitignore`` lines
a product's own ``.gitignore`` handling appends while the module is on.

``.claude/settings.json`` is the checkout's, merged by ``ClaudeSettingsHandler``: every
hook whose ``command`` runs :data:`SCRIPT` is the module's, and nothing else in the file
is. ``merge`` sets that hook to the one matcher group ``group`` renders, in place when
the file already holds it, else appended to ``hooks.PreToolUse``, and drops every other
hook that runs the script (a stale timeout, a hand-edited copy); with ``None`` it only
drops them. A matcher group that held the module's hook beside the checkout's own keeps
the checkout's; ``PreToolUse`` and ``hooks`` go when nothing else is left in them. So the
checkout's own hooks, permissions, env and every other setting stay its own, and turning
the module off leaves the file as it would have been without the module (deleted, when
it held nothing else).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from standards_core.common.report import ConfigError
from standards_core.scaffold import jsonfmt
from standards_core.scaffold import render as rendering
from standards_core.scaffold.handlers import BaseHandler, item

if TYPE_CHECKING:
    from standards_core.product import Product
    from standards_core.scaffold.context import NS, Checkout
    from standards_core.scaffold.engine import Item, Plan
    from standards_core.scaffold.manifest import Entry

MODULE = "claude-code"
# The context key the module's value is under (``context``).
KEY = "claude_code"
SETTINGS = ".claude/settings.json"
SCRIPT = ".claude/hooks/prek-pre-commit.sh"
PRECOMMIT = ".pre-commit-config.yaml"
# Through bash, so a checkout that lost the executable bit (core.fileMode = false) still
# runs it.
COMMAND = f'bash "$CLAUDE_PROJECT_DIR/{SCRIPT}"'
# The .gitignore lines while the module is on: Claude Code's per-developer settings. A
# product appends them to its own .gitignore block (``context``'s ``gitignore``).
GITIGNORE = (
    "# Claude Code: each developer's own settings and permissions (module claude-code);"
    " the\n"
    "# project's are in .claude/settings.json.\n"
    "/.claude/settings.local.json\n"
)


def live(product: Product, ctx: NS, entries: list[Entry], checkout: Checkout) -> bool:
    """Whether ``.pre-commit-config.yaml`` is live: a manifest entry renders it (one of
    its modules on and its ``when`` holding), or, when no entry manages that path, the
    checkout tracks one of its own."""
    managed = False
    for entry in entries:
        if rendering.render_string(product, entry.path, ctx) != PRECOMMIT:
            continue
        managed = True
        if any(ctx.modules.get(m) for m in entry.modules) and rendering.evaluate(
            entry.when, ctx
        ):
            return True
    return not managed and PRECOMMIT in checkout.tracked


def context(
    product: Product, ctx: NS, entries: list[Entry], checkout: Checkout
) -> dict[str, Any]:
    """The ``claude_code`` context value: ``live`` (the entries' condition),
    ``gitignore`` (:data:`GITIGNORE` while the module is on, else ``""``), and what the
    hook script names: ``managed`` (the managed header line, without its newline),
    ``docs`` (``identity.docs_url``), ``cli`` (``identity.cli``, the dev shell's probe) and
    ``env`` (the variable the script hands prek's output through)."""
    identity = product.identity
    return {
        "live": live(product, ctx, entries, checkout),
        "gitignore": GITIGNORE if ctx.modules.get(MODULE) else "",
        "script": SCRIPT,
        "managed": rendering.header(product, "shell", False).rstrip("\n"),
        "docs": identity.docs_url,
        "cli": identity.cli,
        "env": f"{identity.env_prefix}_PREK_OUT",
    }


def group(cfg: Any) -> dict:
    """The matcher group the module renders into ``hooks.PreToolUse``."""
    return {
        "matcher": "Bash",
        "hooks": [
            {"type": "command", "command": COMMAND, "timeout": cfg[MODULE]["timeout"]}
        ],
    }


def _ours(hook: Any) -> bool:
    return (
        isinstance(hook, dict)
        and isinstance(hook.get("command"), str)
        and SCRIPT in hook["command"]
    )


def merge(doc: Any, wanted: dict | None, path: str = SETTINGS) -> dict:
    """``doc`` (the parsed file, ``None`` when there is none) with the module's hook set
    to ``wanted``, or removed when it is ``None``. A shape the merge can't keep the
    checkout's keys in (not an object, ``hooks`` not an object, ``PreToolUse`` not a
    list) is exit 2."""
    if doc is None:
        doc = {}
    if not isinstance(doc, dict):
        raise ConfigError(f"{path} is not a JSON object")
    out = copy.deepcopy(doc)
    hooks = out.get("hooks", {})
    if not isinstance(hooks, dict):
        raise ConfigError(f"{path}: hooks is not an object")
    pre = hooks.get("PreToolUse", [])
    if not isinstance(pre, list):
        raise ConfigError(f"{path}: hooks.PreToolUse is not a list")
    kept: list = []
    placed = False
    for entry in pre:
        if wanted is not None and not placed and entry == wanted:
            kept.append(entry)
            placed = True
            continue
        inner = entry.get("hooks") if isinstance(entry, dict) else None
        if isinstance(inner, list) and any(_ours(h) for h in inner):
            rest = [h for h in inner if not _ours(h)]
            if rest:
                kept.append({**entry, "hooks": rest})
            continue
        kept.append(entry)
    if wanted is not None and not placed:
        kept.append(copy.deepcopy(wanted))
    if kept == pre:
        return out
    if kept:
        hooks["PreToolUse"] = kept
    else:
        hooks.pop("PreToolUse", None)
    if hooks:
        out["hooks"] = hooks
    else:
        out.pop("hooks", None)
    return out


def _parse(text: str | None, path: str) -> Any:
    if text is None:
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e


class ClaudeSettingsHandler(BaseHandler):
    """``claude-settings``: the module's hook group in ``.claude/settings.json``, set
    while the entry is live and dropped otherwise; every other key is the checkout's.
    While the entry is not live, a file the merge can't read is left alone (it is not
    the module's to read)."""

    name = "claude-settings"
    strategies = ("json-merge",)
    merged = True

    def render(
        self,
        plan: Plan,
        entry: Entry,
        path: str,
        current: str | None,
        templates: Path | None,
    ) -> list[Item]:
        ctx = plan.ctx
        on = any(ctx.modules.get(m) for m in entry.modules)
        is_live = on and rendering.evaluate(entry.when, ctx)
        try:
            doc = _parse(current, path)
            merged = merge(doc, group(plan.cfg) if is_live else None, path)
        except ConfigError:
            if is_live:
                raise
            return []
        if doc is None and not is_live:
            return []
        if merged == doc:
            return [item(entry, path, current, current)]
        if not merged:
            return [
                item(
                    entry,
                    path,
                    current,
                    None,
                    "file should not exist (it held only the claude-code hook, which is"
                    " no longer live)",
                )
            ]
        wanted = jsonfmt.dumps(merged, plan.product.json_style)
        problem = "managed keys differ" if doc is not None else ""
        return [item(entry, path, current, wanted, problem)]


def handlers() -> dict[str, BaseHandler]:
    """The module's handlers, registered for a product that opts in."""
    return {"claude-settings": ClaudeSettingsHandler()}
