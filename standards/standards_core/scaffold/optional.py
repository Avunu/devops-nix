"""The optional core modules' code: their handlers and context values (DESIGN §4.2).

``product.CORE_OPTIONAL_MODULES`` names each module and the handlers it registers. A
product that opts into one (``Modules.core_optional``) gets those handlers beside the
core's, and its context value under the module's key; any other product gets neither.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from standards_core.scaffold import claude_code, ports
from standards_core.scaffold.context import ns

if TYPE_CHECKING:
    from standards_core.product import Product
    from standards_core.scaffold.context import NS, Checkout
    from standards_core.scaffold.handlers import Handler
    from standards_core.scaffold.manifest import Entry

# module → (its handlers, its context key, its context value)
_MODULES: dict[str, Any] = {
    claude_code.MODULE: (claude_code.handlers, claude_code.KEY, claude_code.context),
    ports.MODULE: (ports.handlers, ports.KEY, ports.context),
}


def handlers(product: Product) -> dict[str, Handler]:
    """The handlers of the optional core modules ``product`` opts into."""
    out: dict[str, Handler] = {}
    for name in product.modules.core_optional:
        out.update(_MODULES[name][0]())
    return out


def add_context(
    product: Product, ctx: NS, entries: list[Entry], checkout: Checkout
) -> None:
    """``ctx`` with each opted-into module's value under its key; a key the product's
    ``template_globals`` already set is a product bug."""
    for name in product.modules.core_optional:
        _, key, value = _MODULES[name]
        if key in ctx:
            raise RuntimeError(
                f"template_globals shadows the context key {key!r} of the optional core"
                f" module {name}"
            )
        ctx[key] = ns(value(product, ctx, entries, checkout))
