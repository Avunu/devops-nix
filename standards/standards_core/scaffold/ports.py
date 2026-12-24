"""The ``ports`` optional core module (DESIGN §4.2, §8.6): its context value.

The steps are ``standards_core.ci.ports``. The module renders one file, the ``port``
skill (``.claude/skills/port/SKILL.md``), from ``templates/ports/port/SKILL.md``. That
folder is a skill as it stands (the text has no template syntax), so an agent platform
that installs skills from a repository can take it from there; keep it so. The workflow
that calls the steps is the product's own (§8.5), and is live while the module is on.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from standards_core.product import Product
    from standards_core.scaffold.context import NS, Checkout
    from standards_core.scaffold.handlers import Handler
    from standards_core.scaffold.manifest import Entry

MODULE = "ports"
KEY = "ports"
SKILL = ".claude/skills/port/SKILL.md"


def handlers() -> dict[str, Handler]:
    return {}


def context(
    product: Product, ctx: NS, entries: list[Entry], checkout: Checkout
) -> dict[str, Any]:
    """``skill``: the skill's path, for a product's ``.gitignore`` or docs."""
    return {"skill": SKILL}
